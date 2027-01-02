"""
AI选股集成服务

提供AI选股系统的完整功能，包括与核心服务的深度集成：
- 与UnifiedDataManager的集成，获取市场数据
- 与EnhancedIndicatorService的集成，计算技术指标
- 与DatabaseService的集成，存储策略和结果
- 提供可解释性和个性化功能
"""

import asyncio
import hashlib
import json
import traceback
import uuid
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Any, Union, Tuple
from dataclasses import dataclass, field, asdict
from enum import Enum
import pandas as pd
import numpy as np
from concurrent.futures import ThreadPoolExecutor
import warnings

from loguru import logger
from ..containers import ServiceContainer, get_service_container
from ..events import EventBus, get_event_bus
from ..plugin_types import AssetType
from .unified_data_manager import UnifiedDataManager
from .enhanced_indicator_service import EnhancedIndicatorService
from .database_service import DatabaseService
from .cache_service import CacheService
from ..utils.error_collector import ErrorCollector, ErrorType, ErrorSeverity


class SelectionStrategy(Enum):
    """选股策略类型"""
    MOMENTUM_BASED = "momentum"      # 动量策略
    VALUE_BASED = "value"           # 价值策略  
    GROWTH_BASED = "growth"         # 成长策略
    QUALITY_BASED = "quality"       # 质量策略
    DIVIDEND_BASED = "dividend"     # 股息策略
    TECH_ANALYSIS = "technical"     # 技术分析策略
    QUANTITATIVE = "quantitative"   # 量化策略
    HYBRID = "hybrid"               # 混合策略


class RiskLevel(Enum):
    """风险等级"""
    CONSERVATIVE = "conservative"    # 保守型
    MODERATE = "moderate"           # 平衡型
    AGGRESSIVE = "aggressive"       # 激进型


class SelectionStatus(Enum):
    """选股结果状态"""
    PENDING = "pending"
    PROCESSING = "processing"
    COMPLETED = "completed"
    PARTIAL = "partial"
    FAILED = "failed"
    EXPIRED = "expired"


@dataclass
class StockSelectionCriteria:
    """选股标准"""
    # 基础条件
    stock_codes: Optional[List[str]] = None           # 指定股票代码列表
    market_cap_min: Optional[float] = None            # 最小市值（亿元）
    market_cap_max: Optional[float] = None            # 最大市值（亿元）
    max_stocks: int = 50                              # 最大选股数量
    
    # 技术指标条件
    sma_period: int = 20                              # 移动平均周期
    rsi_min: Optional[float] = None                   # RSI最小值
    rsi_max: Optional[float] = None                   # RSI最大值
    macd_signal: Optional[str] = None                 # MACD信号
    volume_threshold: Optional[float] = None          # 成交量阈值
    
    # 财务指标条件
    pe_ratio_min: Optional[float] = None              # 最小市盈率
    pe_ratio_max: Optional[float] = None              # 最大市盈率
    pb_ratio_min: Optional[float] = None              # 最小市净率
    pb_ratio_max: Optional[float] = None              # 最大市净率
    roe_min: Optional[float] = None                   # 最小ROE
    roe_max: Optional[float] = None                   # 最大ROE
    debt_ratio_max: Optional[float] = None            # 最大负债率
    
    # 行业和主题条件
    industries: Optional[List[str]] = None            # 行业列表
    themes: Optional[List[str]] = None                # 主题列表
    
    # 时间和频率条件
    selection_date: datetime = field(default_factory=datetime.now)
    rebalance_frequency: str = "monthly"              # 调仓频率
    time_period: int = 90                             # 时间周期（天）
    data_period: str = "D"                            # 数据周期（D=日线, W=周线, M=月线, 1=1分钟, 5=5分钟, 15=15分钟, 30=30分钟, 60=60分钟）
    
    # 风险和策略条件
    risk_level: RiskLevel = RiskLevel.MODERATE        # 风险等级
    risk_tolerance: str = "moderate"                  # 风险容忍度（用于UI）
    strategy_type: SelectionStrategy = SelectionStrategy.QUANTITATIVE  # 策略类型
    
    # 指标权重
    technical_indicators: Dict[str, float] = field(default_factory=dict)  # 技术指标权重
    fundamental_indicators: Dict[str, float] = field(default_factory=dict)  # 基本面指标权重
    
    # 解释级别
    explanation_level: str = "detailed"  # 解释级别（simple, detailed, technical）
    
    # 自然语言模式
    use_nlp: bool = False  # 是否使用自然语言模式
    nlp_query: str = ""  # 自然语言查询内容

    def __post_init__(self):
        # enabled 类开关 strict_bool:'false' 不得真值启用
        from core.bool_parsing import strict_bool as _sb, is_valid_bool_value as _ivb
        if not _ivb(self.use_nlp):
            raise ValueError(f'use_nlp须布尔: {self.use_nlp!r}')
        self.use_nlp = _sb(self.use_nlp)


@dataclass
class SelectionPerformanceMetrics:
    """选股性能指标"""
    accuracy: float = 0.0
    precision: float = 0.0
    recall: float = 0.0
    f1_score: float = 0.0
    sharpe_ratio: float = 0.0
    max_drawdown: float = 0.0
    win_rate: float = 0.0
    avg_return: float = 0.0
    risk_adjusted_return: float = 0.0


@dataclass
class SelectionExplanation:
    """选股结果解释"""
    stock_code: str                                   # 股票代码
    selection_reason: str                            # 入选原因
    score: float                                     # 评分 (0-100)
    key_indicators: Dict[str, float]                 # 关键指标值
    technical_signals: Dict[str, Any]               # 技术信号
    fundamental_signals: Dict[str, Any]             # 基本面信号
    risk_assessment: Dict[str, Any]                 # 风险评估
    recommendation_strength: str                    # 推荐强度 (strong/moderate/weak)



def survivorship_bias_metadata(*, pool_source: str, selection_date=None,
                               candidate_count: Optional[int] = None,
                               universe_snapshot_date=None,
                               constituent_effective_date=None,
                               pit_universe_available: bool = False,
                               hardcoded_pool: bool = False) -> Dict[str, Any]:
    """Survivorship-bias labelling for a candidate/universe pool.

    There is no point-in-time universe (historical index constituents
    incl. delisted names) in this system, so a pool obtained today --
    current stock list, current industry constituents, user-supplied
    codes, or a hardcoded symbol list -- applied to a historical
    selection/backtest date excludes names that delisted/merged before
    today and inflates results. That must be labelled, not hidden.

    ``constituent_effective_date`` is recorded only when the caller
    actually knows it; it is never fabricated from the selection date.
    ``universe_snapshot_date`` is when the pool list was obtained
    (defaults to now, which is factual for a just-fetched list).
    """
    snapshot = universe_snapshot_date or datetime.now()
    sel = None
    if selection_date is not None:
        try:
            sel = pd.Timestamp(selection_date)
        except Exception:
            sel = None
    from core.bool_parsing import strict_bool as _sb_meta
    pit_universe_available = _sb_meta(pit_universe_available)
    hardcoded_pool = _sb_meta(hardcoded_pool)
    historical = bool(sel is not None
                      and sel.date() < pd.Timestamp(snapshot).date())
    warning = bool(hardcoded_pool
                   or (historical and not pit_universe_available))
    if hardcoded_pool:
        reason = ("硬编码固定股票池用于历史回测：成分是事后选定的存活标的，"
                  "不含回测期内退市/合并标的，收益存在幸存者偏差")
    elif warning:
        reason = ("候选池为当前时点股票列表套用于历史选股日：不含选股日后"
                  "退市/合并标的，无 PIT 历史成分数据，存在幸存者偏差")
    elif historical and pit_universe_available:
        reason = "使用 PIT 历史成分池（含退市标的）"
    else:
        reason = "当前时点选股使用当前候选池，无历史套用"
    return {
        "survivorship_bias_warning": warning,
        "survivorship_bias_reason": reason,
        "pool_source": pool_source,
        "hardcoded_pool": hardcoded_pool,
        "pit_universe_available": pit_universe_available,
        "selection_date": sel.isoformat() if sel is not None else None,
        "candidate_count": candidate_count,
        # When this pool list was obtained (factual), vs when its
        # constituents actually became effective (unknown unless the
        # caller supplies a real effective date -- never fabricated).
        "universe_snapshot_date": pd.Timestamp(snapshot).isoformat(),
        "constituent_effective_date": (
            pd.Timestamp(constituent_effective_date).isoformat()
            if constituent_effective_date is not None else None),
        "constituent_effective_date_known":
            constituent_effective_date is not None,
    }


@dataclass
class StockSelectionResult:
    """选股结果"""
    result_id: str                                    # 结果ID
    strategy_id: str                                  # 策略ID
    selection_date: datetime                         # 选股日期
    status: SelectionStatus                          # 状态
    criteria: StockSelectionCriteria                 # 选股标准
    
    # 选股结果
    selected_stocks: List[str]                       # 选中的股票代码
    stock_scores: Dict[str, float]                   # 股票评分
    weights: Dict[str, float]                        # 权重分配
    
    # 解释和说明
    explanations: List[SelectionExplanation]         # 选股解释
    overall_explanation: str                         # 整体说明
    
    # 性能指标
    portfolio_metrics: Dict[str, Any]               # 组合指标
    backtest_metrics: Optional[Dict[str, Any]] = None  # 回测指标
    
    # 元数据
    created_at: datetime = field(default_factory=datetime.now)
    computation_time: float = 0.0                    # 计算时间
    data_freshness: Dict[str, datetime] = field(default_factory=dict)  # 数据时效性
    error_message: Optional[str] = None             # 错误信息
    # 幸存者偏差标注：当前候选池套历史选股日时为 True，详见
    # survivorship_bias_metadata()；成分生效日未知时为 None 不编造。
    survivorship_bias_warning: bool = False
    universe_metadata: Dict[str, Any] = field(default_factory=dict)


class AISelectionIntegrationService:
    """AI选股集成服务
    
    深度集成现有核心服务，提供完整的AI选股功能
    """
    
    def __init__(self, service_container: Optional[ServiceContainer] = None):
        """初始化AI选股集成服务
        
        Args:
            service_container: 服务容器，用于解析依赖服务
        """
        self._container = service_container or get_service_container()
        if not self._container:
            raise ValueError("无法获取服务容器，请确保服务容器已初始化")
            
        # 解析核心依赖服务
        self._data_manager = self._container.resolve(UnifiedDataManager)
        self._indicator_service = self._container.resolve(EnhancedIndicatorService)
        self._database_service = self._container.resolve(DatabaseService)
        self._event_bus = get_event_bus()
        
        # 解析行业服务
        self._industry_service = None
        try:
            from .industry_service import IndustryService
            self._industry_service = self._container.resolve(IndustryService)
            logger.info("行业服务加载成功")
        except Exception as e:
            logger.warning(f"行业服务加载失败: {e}")
        
        # 解析可解释性服务
        self._explainability_service = None
        try:
            from .ai_explainability_service import AIExplainabilityService
            self._explainability_service = self._container.resolve(AIExplainabilityService)
            logger.info("AI可解释性服务加载成功")
        except Exception as e:
            logger.warning(f"AI可解释性服务加载失败: {e}")
        
        # 线程池用于异步计算
        self._executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="AI_Selection")
        
        # 获取缓存服务
        self._cache_service = self._container.resolve(CacheService)
        
        # 策略注册
        self._strategies: Dict[str, Any] = {}
        self._register_default_strategies()
        
        # LLM 解析器（用于自然语言解析）
        self._llm_parser = None
        self._init_llm_parser()
        
        logger.info("AI选股集成服务初始化完成")
    
    def _init_llm_parser(self):
        """初始化 LLM 解析器"""
        try:
            # 尝试获取 LLM 配置服务
            try:
                from .llm_config_service import LLMConfigService, LLMProvider
                llm_config_service = self._container.resolve(LLMConfigService)
                
                # 获取当前配置
                current_config = llm_config_service.get_current_config()
                if current_config and current_config.api_key:
                    # 根据提供商初始化对应的客户端
                    if current_config.provider == LLMProvider.OPENAI:
                        from openai import OpenAI
                        self._llm_parser = OpenAI(
                            api_key=current_config.api_key,
                            base_url=current_config.base_url,
                            timeout=current_config.timeout
                        )
                        logger.info(f"LLM 解析器初始化成功 (OpenAI - {current_config.model})")
                    elif current_config.provider == LLMProvider.ANTHROPIC:
                        from anthropic import Anthropic
                        self._llm_parser = Anthropic(
                            api_key=current_config.api_key,
                            base_url=current_config.base_url,
                            timeout=current_config.timeout
                        )
                        logger.info(f"LLM 解析器初始化成功 (Anthropic - {current_config.model})")
                    elif current_config.provider == LLMProvider.GOOGLE:
                        import google.generativeai as genai
                        genai.configure(api_key=current_config.api_key)
                        self._llm_parser = genai.GenerativeModel(current_config.model)
                        logger.info(f"LLM 解析器初始化成功 (Google - {current_config.model})")
                    elif current_config.provider == LLMProvider.QIANWEN:
                        import dashscope
                        from dashscope import Generation
                        dashscope.api_key = current_config.api_key
                        self._llm_parser = Generation
                        logger.info(f"LLM 解析器初始化成功 (通义千问 - {current_config.model})")
                    else:
                        logger.warning(f"暂不支持 {current_config.provider.value} 提供商")
                        self._llm_parser = None
                else:
                    logger.warning("未配置 LLM API key，LLM 解析功能不可用")
                    self._llm_parser = None
                    
            except Exception as config_error:
                logger.warning(f"LLM 配置服务不可用，尝试传统方式: {config_error}")
                self._init_llm_parser_legacy()
                
        except ImportError:
            logger.warning("OpenAI 库未安装，LLM 解析功能不可用")
            self._llm_parser = None
        except Exception as e:
            logger.warning(f"LLM 解析器初始化失败: {e}")
            self._llm_parser = None
    
    def _init_llm_parser_legacy(self):
        """使用传统方式初始化 LLM 解析器（向后兼容）"""
        try:
            from openai import OpenAI
            
            api_key = self._get_llm_api_key_legacy()
            if api_key:
                self._llm_parser = OpenAI(api_key=api_key)
                logger.info("LLM 解析器初始化成功（传统方式）")
            else:
                logger.warning("未配置 OpenAI API key，LLM 解析功能不可用")
        except ImportError:
            logger.warning("OpenAI 库未安装，LLM 解析功能不可用")
        except Exception as e:
            logger.warning(f"LLM 解析器初始化失败: {e}")
    
    def _get_llm_api_key_legacy(self) -> Optional[str]:
        """获取 LLM API key（传统方式，向后兼容）
        
        Returns:
            API key 或 None
        """
        try:
            import os
            api_key = os.environ.get('OPENAI_API_KEY')
            if api_key:
                return api_key
            
            try:
                import configparser
                config = configparser.ConfigParser()
                config.read('config.ini', encoding='utf-8')
                if 'AI' in config and 'openai_api_key' in config['AI']:
                    return config['AI']['openai_api_key']
            except Exception:
                pass
            
            return None
        except Exception as e:
            logger.error(f"获取 LLM API key 失败: {e}")
            return None
    
    async def parse_natural_language(
        self,
        user_input: str
    ) -> Dict[str, Any]:
        """解析自然语言输入
        
        Args:
            user_input: 用户输入的自然语言选股需求
            
        Returns:
            解析后的选股条件字典
        """
        if not self._llm_parser:
            logger.warning("LLM 解析器不可用，返回空结果")
            return {}
        
        try:
            # 构建提示词
            prompt = self._build_llm_prompt(user_input)
            
            # 调用 LLM API
            response = self._llm_parser.chat.completions.create(
                model="gpt-4o",
                messages=[
                    {
                        "role": "system",
                        "content": "你是一个专业的股票选股助手，请将用户的自然语言需求转换为结构化的选股条件。"
                    },
                    {
                        "role": "user",
                        "content": prompt
                    }
                ],
                temperature=0.2,
                response_format={"type": "json_object"}
            )
            
            # 解析响应(iter224B:strict_json拒重复键/NaN/溢出,
            # schema白名单/范围/枚举校验,不合规返{}错误形状不透传)
            content = response.choices[0].message.content
            if not isinstance(content, str) or not content.strip() \
                    or len(content) > 100000:
                raise ValueError('LLM输出须非空JSON文本且<=100000字符')
            from core.strict_json import strict_json_loads
            parsed_result = self._validate_parsed_conditions(
                strict_json_loads(content))
            self.last_llm_parse_error = None
            logger.info(f"LLM 解析成功: {parsed_result}")
            return parsed_result

        except Exception as e:
            self.last_llm_parse_error = f'{type(e).__name__}: {e}'
            logger.error(f"LLM 解析失败: {e}")
            return {}
    
    def _build_llm_prompt(self, user_input: str) -> str:
        """构建 LLM 提示词
        
        Args:
            user_input: 用户输入
            
        Returns:
            提示词字符串
        """
        from core.utils.prompt_guard import wrap_untrusted
        prompt = f"""
请将以下选股需求转换为结构化的选股条件，输出 JSON 格式：

{wrap_untrusted(user_input, '用户需求')}

请输出以下字段（如果用户没有提到某个条件，则不包含该字段）：
- market_cap_min: 最小市值（亿元）
- market_cap_max: 最大市值（亿元）
- pe_ratio_min: 最小市盈率
- pe_ratio_max: 最大市盈率
- pb_ratio_min: 最小市净率
- pb_ratio_max: 最大市净率
- roe_min: 最小ROE
- roe_max: 最大ROE
- industries: 行业列表（数组）
- themes: 主题列表（数组）
- risk_level: 风险等级（conservative/moderate/aggressive）
- strategy_type: 策略类型（momentum/value/growth/quality/technical/quantitative/hybrid）
- technical_indicators: 技术指标权重字典（可选），如 {{"MA5": 0.1, "MACD": 0.15, "RSI": 0.1}}
- fundamental_indicators: 基本面指标权重字典（可选），如 {{"PE估值": 0.2, "ROE": 0.2}}
- max_stocks: 最大选股数量（可选），默认50
- time_period: 分析时间周期（天）（可选），默认90

示例输出：
{{
    "market_cap_min": 100,
    "pe_ratio_max": 20,
    "roe_min": 15,
    "industries": ["科技", "医药"],
    "risk_level": "moderate",
    "strategy_type": "growth",
    "technical_indicators": {{"MA5": 0.1, "MACD": 0.15}},
    "fundamental_indicators": {{"PE估值": 0.2, "ROE": 0.2}},
    "max_stocks": 50,
    "time_period": 90
}}
"""
        return prompt
    
    async def select_stocks_with_nlp(
        self,
        user_input: str,
        strategy_type: SelectionStrategy = SelectionStrategy.QUANTITATIVE
    ) -> StockSelectionResult:
        """使用自然语言输入进行选股
        
        Args:
            user_input: 用户输入的自然语言选股需求
            strategy_type: 默认策略类型
            
        Returns:
            选股结果
        """
        try:
            # 1. 使用 LLM 解析自然语言
            logger.info(f"开始解析自然语言: {user_input}")
            parsed_conditions = await self.parse_natural_language(user_input)
            
            if not parsed_conditions:
                # 批次7: 解析失败不再静默套默认条件报成功
                raise ValueError(
                    "自然语言解析失败 (LLM 不可用或输出不合规), "
                    "未执行选股, 不以默认条件冒充用户需求")
            else:
                # 2. 转换为选股标准
                criteria = self._convert_parsed_to_criteria(parsed_conditions, strategy_type)
            
            # 3. 执行选股
            result = await self.select_stocks_with_explanation(
                strategy_id=strategy_type.value,
                criteria=criteria
            )
            
            # 4. 添加自然语言输入到结果
            result.overall_explanation = f"基于自然语言需求 '{user_input}' 的选股结果：\n{result.overall_explanation}"
            
            return result
            
        except Exception as e:
            logger.error(f"自然语言选股失败: {e}")
            raise
    
    def _convert_parsed_to_criteria(
        self,
        parsed: Dict[str, Any],
        default_strategy: SelectionStrategy
    ) -> StockSelectionCriteria:
        """将 LLM 解析结果转换为选股标准
        
        Args:
            parsed: LLM 解析结果
            default_strategy: 默认策略类型
            
        Returns:
            选股标准
        """
        parsed = self._validate_parsed_conditions(parsed)
        # 映射风险等级
        risk_level_map = {
            "conservative": RiskLevel.CONSERVATIVE,
            "moderate": RiskLevel.MODERATE,
            "aggressive": RiskLevel.AGGRESSIVE
        }
        
        # 映射策略类型
        strategy_map = {
            "momentum": SelectionStrategy.MOMENTUM_BASED,
            "value": SelectionStrategy.VALUE_BASED,
            "growth": SelectionStrategy.GROWTH_BASED,
            "quality": SelectionStrategy.QUALITY_BASED,
            "technical": SelectionStrategy.TECH_ANALYSIS,
            "quantitative": SelectionStrategy.QUANTITATIVE,
            "hybrid": SelectionStrategy.HYBRID
        }
        
        # 创建选股标准
        criteria = StockSelectionCriteria(
            strategy_type=strategy_map.get(
                parsed.get('strategy_type'),
                default_strategy
            ),
            risk_level=risk_level_map.get(
                parsed.get('risk_level'),
                RiskLevel.MODERATE
            ),
            market_cap_min=parsed.get('market_cap_min'),
            market_cap_max=parsed.get('market_cap_max'),
            pe_ratio_min=parsed.get('pe_ratio_min'),
            pe_ratio_max=parsed.get('pe_ratio_max'),
            pb_ratio_min=parsed.get('pb_ratio_min'),
            pb_ratio_max=parsed.get('pb_ratio_max'),
            roe_min=parsed.get('roe_min'),
            roe_max=parsed.get('roe_max'),
            industries=parsed.get('industries'),
            themes=parsed.get('themes'),
            technical_indicators=parsed.get('technical_indicators', {}),
            fundamental_indicators=parsed.get('fundamental_indicators', {}),
            max_stocks=parsed.get('max_stocks', 50),
            time_period=parsed.get('time_period', 90)
        )
        
        return criteria
        

    # LLM 输出权重键别名 -> 策略内部键名
    _WEIGHT_KEY_ALIASES = {
        'PE比率': 'PE估值', 'PB比率': 'PB估值', '负债率': '资产负债率',
        'PE': 'PE估值', 'PB': 'PB估值',
    }

    @classmethod
    def _validate_parsed_conditions(cls, parsed):
        """LLM 解析输出 schema 校验 (批次7: 此前无校验, 任意
        类型/范围直接进 criteria)。不合格抛 ValueError。"""
        import math as _math
        if not isinstance(parsed, dict) or not parsed:
            raise ValueError("LLM 解析结果为空或非对象")
        _allowed = {'market_cap_min', 'market_cap_max', 'pe_ratio_min',
                    'pe_ratio_max', 'pb_ratio_min', 'pb_ratio_max',
                    'roe_min', 'roe_max', 'industries', 'themes',
                    'risk_level', 'strategy_type', 'technical_indicators',
                    'fundamental_indicators', 'max_stocks', 'time_period'}
        _unknown = set(parsed) - _allowed
        if _unknown:
            raise ValueError(f"LLM 输出含白名单外字段拒绝透传: {sorted(_unknown)}")
        numeric = ('market_cap_min', 'market_cap_max', 'pe_ratio_min',
                   'pe_ratio_max', 'pb_ratio_min', 'pb_ratio_max',
                   'roe_min', 'roe_max')
        out = {}
        for k in numeric:
            v = parsed.get(k)
            if v is None:
                continue
            if isinstance(v, bool) or not isinstance(v, (int, float)) \
                    or not _math.isfinite(float(v)):
                raise ValueError(f"LLM 字段 {k} 非有限数值: {v!r}")
            out[k] = float(v)
        _ranges = {'market_cap_min': (0, 1e7), 'market_cap_max': (0, 1e7),
                   'pe_ratio_min': (-10000, 10000), 'pe_ratio_max': (-10000, 10000),
                   'pb_ratio_min': (0, 1000), 'pb_ratio_max': (0, 1000),
                   'roe_min': (-1000, 1000), 'roe_max': (-1000, 1000)}
        for k, (lo_v, hi_v) in _ranges.items():
            if k in out and not (lo_v < out[k] <= hi_v if k.startswith(('market_cap', 'pb_'))
                                 else lo_v <= out[k] <= hi_v):
                raise ValueError(f"LLM 字段 {k} 越界 ({lo_v},{hi_v}]: {out[k]}")
            if k.startswith('pe_') and out.get(k) == 0:
                raise ValueError(f"LLM 字段 {k} 不得为0")
        for lo, hi in (('market_cap_min', 'market_cap_max'),
                       ('pe_ratio_min', 'pe_ratio_max'),
                       ('pb_ratio_min', 'pb_ratio_max'),
                       ('roe_min', 'roe_max')):
            if lo in out and hi in out and out[lo] > out[hi]:
                raise ValueError(f"LLM 字段 {lo} > {hi}")
        for k in ('industries', 'themes'):
            v = parsed.get(k)
            if v is None:
                continue
            if not isinstance(v, list) or len(v) > 50 or not all(
                    isinstance(x, str) and x.strip() and len(x) <= 100 for x in v) \
                    or len(set(v)) != len(v):
                raise ValueError(f"LLM 字段 {k} 须为<=50个不重复非空字符串数组")
            out[k] = list(v)
        if parsed.get('risk_level') is not None:
            if parsed['risk_level'] not in (
                    'conservative', 'moderate', 'aggressive'):
                raise ValueError(f"LLM risk_level 非法: {parsed['risk_level']!r}")
            out['risk_level'] = parsed['risk_level']
        if parsed.get('strategy_type') is not None:
            if parsed['strategy_type'] not in (
                    'momentum', 'value', 'growth', 'quality',
                    'technical', 'quantitative', 'hybrid'):
                raise ValueError(
                    f"LLM strategy_type 非法: {parsed['strategy_type']!r}")
            out['strategy_type'] = parsed['strategy_type']
        for k, lo, hi in (('max_stocks', 1, 500), ('time_period', 1, 3650)):
            v = parsed.get(k)
            if v is None:
                continue
            if isinstance(v, bool) or not isinstance(v, (int, float)) \
                    or not _math.isfinite(float(v)) or float(v) != int(float(v)) \
                    or not (lo <= v <= hi):
                raise ValueError(f"LLM 字段 {k} 须整数且在 [{lo},{hi}]: {v!r}")
            out[k] = int(v)
        for k in ('technical_indicators', 'fundamental_indicators'):
            v = parsed.get(k) or {}
            if not isinstance(v, dict):
                raise ValueError(f"LLM 字段 {k} 须为权重字典")
            if len(v) > 50:
                raise ValueError(f"LLM 字段 {k} 权重项超上限50")
            weights = {}
            for wk, wv in v.items():
                if not isinstance(wk, str) or not wk.strip():
                    raise ValueError(f"LLM 权重键非法: {wk!r}")
                if isinstance(wv, bool) or not isinstance(wv, (int, float)) \
                        or not _math.isfinite(float(wv)) or not (0 <= wv <= 1):
                    raise ValueError(f"LLM 权重 {wk} 须在[0,1]: {wv!r}")
                _wk = cls._WEIGHT_KEY_ALIASES.get(str(wk), str(wk))
                if _wk in weights and weights[_wk] != float(wv):
                    raise ValueError(f"LLM 权重别名冲突: {_wk}")
                weights[_wk] = float(wv)
            out[k] = weights
        return out

    @staticmethod
    def _fundamental_value(data, *names):
        """别名统一解析:主名/别名任一有限值可用;多名同时出现须互核一致,
        冲突或一有效一垃圾返回 None(未评估/fail-closed),不静默取一。
        None 视为缺失可由别名补位。"""
        fd = (data or {}).get('fundamental_data') or {}
        if not isinstance(fd, dict):
            return None
        import math as _m
        values, invalid = [], False
        for n in names:
            if n not in fd or fd.get(n) is None:
                continue
            v = fd.get(n)
            if isinstance(v, bool):
                invalid = True
                continue
            try:
                fv = float(v)
            except (TypeError, ValueError):
                invalid = True
                continue
            if not _m.isfinite(fv):
                invalid = True
                continue
            values.append(fv)
        if invalid or not values:
            return None
        first = values[0]
        if any(abs(v - first) > 1e-9 * max(1.0, abs(v), abs(first))
               for v in values[1:]):
            return None
        return first

    @classmethod
    def _passes_fundamental_filters(cls, data, criteria):
        """PE/PB/ROE/负债率过滤真执行 (批次7: 此前只存不执行)。
        指定了过滤但基本面缺失 -> 不通过 (fail-closed)。"""
        checks = [
            (criteria.pe_ratio_min, criteria.pe_ratio_max,
             ('pe_ratio', 'pe')),
            (criteria.pb_ratio_min, criteria.pb_ratio_max,
             ('pb_ratio', 'pb')),
            (criteria.roe_min, criteria.roe_max, ('roe',)),
            (None, criteria.debt_ratio_max,
             ('debt_ratio', 'asset_liability_ratio')),
        ]
        for lo, hi, names in checks:
            if lo is None and hi is None:
                continue
            v = cls._fundamental_value(data, *names)
            if v is None:
                return False
            if lo is not None and v < lo:
                return False
            if hi is not None and v > hi:
                return False
        return True

    @classmethod
    def _require_fundamental_coverage(cls, stock_data, required,
                                      strategy_name):
        """基本面策略覆盖门槛: 核心字段齐全的股票才参选;
        无一达标抛 ValueError (批次7: 此前全零分任意选股报成功)。
        零/负增长是真实数据, 只查存在性不查正负。"""
        kept = {}
        for code, data in stock_data.items():
            if all(cls._fundamental_value(data, *names) is not None
                   for names in required):
                kept[code] = data
        if not kept:
            raise ValueError(
                f"{strategy_name}策略基本面数据覆盖不足: "
                f"{len(stock_data)} 只候选无一具备核心字段 "
                f"{[n[0] for n in required]}, 拒绝以全零分任意选股")
        if len(kept) < len(stock_data):
            logger.warning(
                f"{strategy_name}策略基本面覆盖 {len(kept)}/"
                f"{len(stock_data)}, 其余剔除")
        return kept

    def _register_default_strategies(self):
        """注册默认选股策略"""
        self._strategies = {
            SelectionStrategy.MOMENTUM_BASED: self._momentum_strategy,
            SelectionStrategy.VALUE_BASED: self._value_strategy,
            SelectionStrategy.GROWTH_BASED: self._growth_strategy,
            SelectionStrategy.QUALITY_BASED: self._quality_strategy,
            SelectionStrategy.TECH_ANALYSIS: self._technical_strategy,
            SelectionStrategy.QUANTITATIVE: self._quantitative_strategy,
            SelectionStrategy.HYBRID: self._hybrid_strategy
        }
        
    async def create_selection_strategy(
        self,
        name: str,
        description: str,
        criteria: StockSelectionCriteria,
        user_id: Optional[str] = None
    ) -> str:
        """创建选股策略
        
        Args:
            name: 策略名称
            description: 策略描述
            criteria: 选股标准
            user_id: 用户ID
            
        Returns:
            策略ID
        """
        strategy_id = str(uuid.uuid4())
        
        # 保存策略到数据库
        strategy_data = {
            "strategy_id": strategy_id,
            "name": name,
            "description": description,
            "criteria": asdict(criteria),
            "user_id": user_id,
            "created_at": datetime.now(),
            "is_active": True,
            "performance_metrics": {},
            "backtest_result": {}
        }
        
        try:
            # 使用DatabaseService保存策略
            if hasattr(self._database_service, 'save_ai_strategy'):
                _r = await self._database_service.save_ai_strategy(strategy_data)
                from core.bool_parsing import receipt_ok as _rok37
                if not _rok37(_r, none_ok=True):
                    raise RuntimeError('save_ai_strategy 返回 False,未落盘')
            else:
                # 如果DatabaseService没有相应方法，直接保存到数据库
                await self._save_strategy_to_db(strategy_data)
                
            logger.info(f"选股策略创建成功: {name} (ID: {strategy_id})")
            return strategy_id
            
        except Exception as e:
            logger.error(f"创建选股策略失败: {e}")
            raise
    
    async def select_stocks_with_explanation(
        self,
        strategy_id: str,
        criteria: Optional[StockSelectionCriteria] = None,
        error_collector: Optional[ErrorCollector] = None,
        progress_callback: Optional[callable] = None
    ) -> StockSelectionResult:
        """执行选股并生成解释
        
        Args:
            strategy_id: 策略ID
            criteria: 选股标准（可选，如果为None则使用策略中保存的标准）
            error_collector: 错误收集器
            progress_callback: 进度回调函数 callback(progress_percent, status_message)
            
        Returns:
            选股结果
        """
        start_time = datetime.now()
        
        # 初始化错误收集器
        if error_collector is None:
            error_collector = ErrorCollector()
        
        try:
            # 获取策略信息
            if progress_callback:
                progress_callback(5, "获取策略信息...")
            try:
                strategy_data = await self._get_strategy_by_id(strategy_id)
                if not strategy_data:
                    raise ValueError(f"策略 {strategy_id} 不存在")
            except Exception as e:
                error_collector.add_error(
                    error_type=ErrorType.DATABASE,
                    error_message=f"获取策略信息失败: {str(e)}",
                    severity=ErrorSeverity.HIGH
                )
                raise
                
            # 准备选股标准
            selection_criteria = criteria or StockSelectionCriteria(**strategy_data["criteria"])
            
            # 验证选股标准
            self._validate_selection_criteria(selection_criteria)
            
            # 检查缓存（优化版 - 改进缓存键设计）
            if progress_callback:
                progress_callback(8, "检查缓存...")
            
            # 缓存键必须覆盖全部 criteria 字段（stock_codes/time_period/
            # data_period/strategy_type 等任一不同都不得命中旧结果）
            cache_key = self._selection_cache_key(strategy_id, selection_criteria)
            cached_result = self._get_cached_result(cache_key)
            if cached_result:
                logger.info("返回缓存的选股结果")
                if progress_callback:
                    progress_callback(100, "完成（使用缓存）")
                return cached_result
            
            # 发布事件：开始选股
            self._event_bus.publish("ai_selection.started",
                strategy_id=strategy_id,
                criteria=asdict(selection_criteria)
            )
            
            # 执行选股
            result = await self._execute_selection(strategy_id, selection_criteria, error_collector, progress_callback)
            
            # 保存结果到数据库（必须在生成解释之前，确保 result_id 存在于数据库中）
            if progress_callback:
                progress_callback(92, "保存选股结果...")
            await self._save_selection_result(result)
            
            # 生成解释
            if progress_callback:
                progress_callback(95, "生成选股解释...")
            result.explanations = await self._generate_explanations(result, selection_criteria, error_collector)
            result.overall_explanation = await self._generate_overall_explanation(result)
            
            # 计算性能指标(合并保留 detailed_scores 等既有字段,不整体覆盖)
            if progress_callback:
                progress_callback(98, "计算组合指标...")
            _pm = await self._calculate_portfolio_metrics(result)
            _old_pm = result.portfolio_metrics if isinstance(result.portfolio_metrics, dict) else {}
            result.portfolio_metrics = {**_old_pm, **(_pm or {})}
            if 'detailed_scores' in _old_pm:
                result.portfolio_metrics['detailed_scores'] = _old_pm['detailed_scores']

            _failed = getattr(result.status, 'value', str(result.status)).lower() in ('failed', 'error')
            _partial = getattr(result.status, 'value', str(result.status)).lower() == 'partial'
            if _partial:
                result.portfolio_metrics = {**(result.portfolio_metrics or {}), 'degraded': True}
            if _failed or _partial:
                self._event_bus.publish("ai_selection.failed",
                    strategy_id=strategy_id, result_id=result.result_id)
            else:
                # 缓存结果(FAILED不写成功缓存防失败复活)
                self._cache_result(cache_key, result)
                self._event_bus.publish("ai_selection.completed",
                    strategy_id=strategy_id,
                    result_id=result.result_id,
                    selected_stocks=result.selected_stocks
                )
            
            result.computation_time = (datetime.now() - start_time).total_seconds()
            
            if progress_callback:
                progress_callback(100, "选股失败" if _failed else ("选股部分完成(降级)" if _partial else "选股完成"))
            
            logger.info(f"选股完成: {strategy_id}, 选中 {len(result.selected_stocks)} 只股票")
            return result
            
        except Exception as e:
            logger.error(f"选股失败: {e}")
            
            # 记录到错误收集器
            error_collector.add_error(
                error_type=ErrorType.STRATEGY,
                error_message=f"选股失败: {str(e)}",
                error_detail=traceback.format_exc(),
                severity=ErrorSeverity.CRITICAL
            )
            
            # 发布失败事件
            self._event_bus.publish("ai_selection.failed",
                strategy_id=strategy_id,
                error=str(e)
            )
            raise
    
    async def _execute_selection(
        self,
        strategy_id: str,
        criteria: StockSelectionCriteria,
        error_collector: ErrorCollector,
        progress_callback: Optional[callable] = None
    ) -> StockSelectionResult:
        """执行具体的选股逻辑
        
        Args:
            strategy_id: 策略ID
            criteria: 选股标准
            error_collector: 错误收集器
            progress_callback: 进度回调函数 callback(progress_percent, status_message)
        """
        result_id = str(uuid.uuid4())
        
        # 获取候选股票列表
        if progress_callback:
            progress_callback(10, "获取候选股票列表...")
        _cand = await self._get_candidate_stocks(criteria, error_collector)
        if isinstance(_cand, tuple):
            candidate_stocks, _pool_meta = _cand
        else:  # 兼容旧替身/调用
            candidate_stocks, _pool_meta = _cand, {}
        universe_metadata = survivorship_bias_metadata(
            pool_source=_pool_meta.get('source', 'unknown'),
            selection_date=criteria.selection_date,
            candidate_count=len(candidate_stocks))
        if universe_metadata['survivorship_bias_warning']:
            logger.warning(
                f"幸存者偏差警告: {universe_metadata['survivorship_bias_reason']} "
                f"(pool_source={universe_metadata['pool_source']}, "
                f"selection_date={universe_metadata['selection_date']}, "
                f"constituent_effective_date=None/未知)")

        if not candidate_stocks:
            _severe = [e for e in getattr(error_collector, '_errors', [])
                       if getattr(e, 'severity', None) in (ErrorSeverity.HIGH, ErrorSeverity.CRITICAL)]
            return StockSelectionResult(
                result_id=result_id,
                strategy_id=strategy_id,
                selection_date=criteria.selection_date,
                status=SelectionStatus.FAILED if _severe else SelectionStatus.COMPLETED,
                criteria=criteria,
                selected_stocks=[],
                stock_scores={},
                weights={},
                explanations=[],
                overall_explanation=("候选池获取失败, 选股未完成" if _severe else "没有找到符合条件的股票"),
                portfolio_metrics={},
                survivorship_bias_warning=(
                    universe_metadata['survivorship_bias_warning']),
                universe_metadata=universe_metadata
            )
        
        # 获取股票数据
        if progress_callback:
            progress_callback(20, f"获取 {len(candidate_stocks)} 只股票的数据...")
        stock_data = await self._get_stock_data_batch(candidate_stocks, criteria, error_collector)
        _coverage = (len(stock_data)/len(candidate_stocks)) if candidate_stocks else 0
        _severe2 = [e for e in getattr(error_collector,'_errors',[])
                    if getattr(e,'severity',None) in (ErrorSeverity.HIGH,ErrorSeverity.CRITICAL)]
        if _coverage == 0:
            return StockSelectionResult(result_id=result_id, strategy_id=strategy_id,
                selection_date=criteria.selection_date, status=SelectionStatus.FAILED,
                criteria=criteria, selected_stocks=[], stock_scores={}, weights={},
                explanations=[], overall_explanation="候选数据全失败,选股未完成",
                portfolio_metrics={'coverage':0.0,'degraded':True},
                survivorship_bias_warning=universe_metadata['survivorship_bias_warning'],
                universe_metadata=universe_metadata)
        
        # 执行策略计算
        if progress_callback:
            progress_callback(50, "执行选股策略...")
        strategy_func = self._strategies.get(criteria.strategy_type, self._quantitative_strategy)
        selected_stocks, scores, detailed_scores = await self._run_strategy(strategy_func, stock_data, criteria, error_collector)
        
        # 计算权重
        if progress_callback:
            progress_callback(80, "计算权重分配...")
        weights = self._calculate_weights(selected_stocks, scores, criteria)
        if selected_stocks and not weights:
            # 全零/负分无区分度:不编造等权组合,诚实空选股
            return StockSelectionResult(result_id=result_id, strategy_id=strategy_id,
                selection_date=criteria.selection_date, status=SelectionStatus.PARTIAL,
                criteria=criteria, selected_stocks=[], stock_scores={}, weights={},
                explanations=[], overall_explanation="候选评分全零/负分,无合格选股(未编造权重)",
                portfolio_metrics={'coverage': _coverage, 'degraded': True,
                                   'reason': 'non_positive_scores'},
                survivorship_bias_warning=universe_metadata['survivorship_bias_warning'],
                universe_metadata=universe_metadata)
        
        # 保存详细评分到结果
        if progress_callback:
            progress_callback(90, "整理选股结果...")
        
        result = StockSelectionResult(
            result_id=result_id,
            strategy_id=strategy_id,
            selection_date=criteria.selection_date,
            status=(SelectionStatus.PARTIAL if (_coverage < 1 or _severe2) else SelectionStatus.COMPLETED),
            criteria=criteria,
            selected_stocks=selected_stocks,
            stock_scores=dict(zip(selected_stocks, [scores[stock] for stock in selected_stocks])),
            weights=weights,
            explanations=[],  # 将在后续步骤中填充
            overall_explanation="",  # 将在后续步骤中填充
            portfolio_metrics={},  # 将在后续步骤中更新
            survivorship_bias_warning=(
                universe_metadata['survivorship_bias_warning']),
            universe_metadata=universe_metadata
        )
        
        # 将详细评分存储到 result 的 metadata 中
        result.portfolio_metrics = {
            "detailed_scores": detailed_scores,
            "computation_time": 0.0,  # 将在后续更新
            "survivorship_bias_warning": (
                universe_metadata['survivorship_bias_warning']),
            "universe_metadata": universe_metadata,
        }
        
        return result
    
    async def _get_candidate_stocks(self, criteria: StockSelectionCriteria, error_collector: ErrorCollector) -> List[str]:
        """获取候选股票列表（来源记入 _last_candidate_pool_source 供
        幸存者偏差标注；均为当前时点列表，无 PIT 历史成分）"""
        _meta = {'source': 'unknown', 'partial': False, 'missing_industries': []}
        if criteria.stock_codes:
            _meta['source'] = 'criteria_stock_codes_user_supplied'
            return list(criteria.stock_codes), _meta
            
        # 使用实际数据服务获取候选股票
        try:
            candidate_stocks = []
            
            # 如果指定了行业筛选，使用批量获取行业股票
            if criteria.industries:
                try:
                    # 批量获取所有行业的股票
                    industry_stocks_dict = await self._get_industry_stocks_batch(criteria.industries)
                    
                    # 合并所有行业的股票;逐行业缺失须标记,部分池不冒充完整
                    _missing = [i for i in criteria.industries
                                if not industry_stocks_dict.get(i)]
                    if _missing:
                        _meta['partial'] = True
                        _meta['missing_industries'] = _missing
                        error_collector.add_error(
                            error_type=ErrorType.DATA_FETCH,
                            error_message=f"指定行业部分成分缺失: {_missing}",
                            error_detail="候选池为部分集,非完整指定行业池",
                            severity=ErrorSeverity.HIGH)
                    else:
                        _meta['partial'] = False
                        _meta['missing_industries'] = []
                    for industry, stocks in industry_stocks_dict.items():
                        candidate_stocks.extend(stocks)
                        logger.info(f"行业 {industry} 获取到 {len(stocks)} 只股票")
                except Exception as e:
                    error_collector.add_error(
                        error_type=ErrorType.DATA_FETCH,
                        error_message=f"批量获取行业股票列表失败",
                        error_detail=str(e),
                        severity=ErrorSeverity.HIGH
                    )
                    # 回退到逐个获取
                    for industry in criteria.industries:
                        try:
                            industry_stocks = await self._get_industry_stocks(industry)
                            candidate_stocks.extend(industry_stocks)
                        except Exception as e:
                            error_collector.add_error(
                                error_type=ErrorType.DATA_FETCH,
                                error_message=f"获取行业 {industry} 股票列表失败",
                                error_detail=str(e),
                                severity=ErrorSeverity.MEDIUM
                            )
                            continue
            
            if candidate_stocks:
                _meta['source'] = 'industry_constituents_current'
            if criteria.industries and not candidate_stocks:
                # 指定行业但成分为空/查询失败: 禁止回退全池静默扩大选股范围
                error_collector.add_error(
                    error_type=ErrorType.DATA_FETCH,
                    error_message="指定行业成分股为空或查询失败, 中止选股不回退全池",
                    error_detail=str(criteria.industries),
                    severity=ErrorSeverity.HIGH)
                return [], _meta
            # 如果没有指定行业，获取主要股票池
            if not candidate_stocks:
                candidate_stocks, _src, _partial = await self._get_main_stock_pool(criteria, error_collector)
                _meta['source'] = _src
                _meta['partial'] = _meta['partial'] or _partial
            
            # 应用市值筛选
            if criteria.market_cap_min or criteria.market_cap_max:
                candidate_stocks = await self._filter_stocks_by_market_cap(
                    candidate_stocks, criteria.market_cap_min, criteria.market_cap_max, error_collector,
                    criteria=criteria
                )
            
            # 去重保序(set顺序不确定致截断/并列选择不稳定)
            candidate_stocks = list(dict.fromkeys(candidate_stocks))
            
            logger.info(f"获取候选股票 {len(candidate_stocks)} 只")
            return candidate_stocks, _meta
            
        except Exception as e:
            error_collector.add_error(
                error_type=ErrorType.DATA_FETCH,
                error_message="获取候选股票失败",
                error_detail=str(e),
                severity=ErrorSeverity.HIGH
            )
            if criteria.industries:
                return [], {'source': 'unknown', 'partial': True, 'missing_industries': list(criteria.industries)}
            _stocks, _src, _partial = await self._get_main_stock_pool(criteria, error_collector)
            return _stocks, {'source': _src, 'partial': _partial, 'missing_industries': []}
    
    async def _get_industry_stocks_batch(self, industries: List[str]) -> Dict[str, List[str]]:
        """批量获取指定行业的股票列表"""
        try:
            # 使用IndustryService批量获取行业股票
            if self._industry_service and hasattr(self._industry_service, 'get_industry_stocks_batch'):
                stocks_dict = self._industry_service.get_industry_stocks_batch(industries)
                # 转换为股票代码列表
                return {
                    industry: [stock.get('code', '') for stock in stocks if stock.get('code')]
                    for industry, stocks in stocks_dict.items()
                }
            
            # 如果无法批量获取，回退到逐个获取
            result = {}
            for industry in industries:
                stocks = await self._get_industry_stocks(industry)
                result[industry] = stocks
            return result
            
        except Exception as e:
            logger.error(f"批量获取行业股票列表失败: {e}")
            # 回退到逐个获取
            result = {}
            for industry in industries:
                stocks = await self._get_industry_stocks(industry)
                result[industry] = stocks
            return result
    
    async def _get_industry_stocks(self, industry: str) -> List[str]:
        """获取指定行业的股票列表"""
        try:
            # 使用数据库服务获取行业股票
            if hasattr(self._database_service, 'get_stocks_by_industry'):
                stocks = await self._database_service.get_stocks_by_industry(industry)
                return [stock.get('code', '') for stock in stocks if stock.get('code')]
            
            # 使用数据管理器获取行业股票
            if hasattr(self._data_manager, 'get_industry_stocks'):
                stocks = await self._data_manager.get_industry_stocks(industry)
                return [stock for stock in stocks if stock]
            
            # 如果无法获取行业股票，返回空列表并标记
            logger.warning(f"无法获取行业 {industry} 的股票列表")
            self.last_industry_error = f'industry_unavailable:{industry}'
            return []

        except Exception as e:
            logger.error(f"获取行业 {industry} 股票列表失败: {e}")
            self.last_industry_error = str(e)
            return []
    
    async def _get_main_stock_pool(self, criteria: StockSelectionCriteria, error_collector: ErrorCollector) -> List[str]:
        """获取主要股票池"""
        try:
            # 使用UnifiedDataManager获取主要股票
            if hasattr(self._data_manager, 'get_main_stock_pool'):
                stocks = await self._data_manager.get_main_stock_pool()
                return [stock for stock in stocks if stock], 'main_stock_pool_current', False
            
            # 使用StockService获取股票列表
            if hasattr(self._data_manager, 'get_stock_list'):
                _partial = False
                stock_list = self._data_manager.get_stock_list()
                if stock_list is not None and not stock_list.empty:
                    _a = getattr(stock_list, 'attrs', {}) or {}
                    if _a.get('partial') or _a.get('degraded') or _a.get('is_degraded') or _a.get('error') or (_a.get('complete') is False or str(_a.get('complete')).strip().lower() in ('false','0')):
                        error_collector.add_error(error_type=ErrorType.DATA_FETCH,
                            error_message="候选股票池不完整(partial/degraded)",
                            error_detail=str(_a.get('error') or 'partial_pool'),
                            severity=ErrorSeverity.MEDIUM)
                        _partial = True
                    return (stock_list['code'].tolist() if 'code' in stock_list.columns else []), 'stock_list_current', _partial
            
            logger.warning("无法获取主要股票池")
            _err = None
            try:
                _sl = self._data_manager.get_stock_list() if hasattr(self._data_manager,'get_stock_list') else None
                _err = getattr(_sl,'attrs',{}).get('error') if _sl is not None else None
            except Exception: pass
            error_collector.add_error(error_type=ErrorType.DATA_FETCH,
                error_message="候选池为空/查询失败", error_detail=str(_err or 'empty_pool'),
                severity=ErrorSeverity.HIGH)
            return [], 'unknown', True
            
        except Exception as e:
            error_collector.add_error(
                error_type=ErrorType.DATA_FETCH,
                error_message="获取主要股票池失败",
                error_detail=str(e),
                severity=ErrorSeverity.HIGH
            )
            return [], 'unknown', True
    
    @staticmethod
    def _selection_cache_key(strategy_id: str,
                             criteria: StockSelectionCriteria) -> str:
        """选股缓存键：strategy_id + selection_date + 全部 criteria 字段哈希。

        旧键只含 max_stocks/市值/行业等少数字段，stock_codes、time_period、
        data_period、strategy_type、技术/财务阈值不同也会误命中旧结果。
        这里逐字段枚举 StockSelectionCriteria 全部字段，新增字段须同步补入。
        """
        def _enum(v):
            return v.value if isinstance(v, Enum) else v
        params_dict = {
            'stock_codes': list(criteria.stock_codes) if criteria.stock_codes else None,
            'market_cap_min': criteria.market_cap_min,
            'market_cap_max': criteria.market_cap_max,
            'max_stocks': criteria.max_stocks,
            'sma_period': criteria.sma_period,
            'rsi_min': criteria.rsi_min,
            'rsi_max': criteria.rsi_max,
            'macd_signal': criteria.macd_signal,
            'volume_threshold': criteria.volume_threshold,
            'pe_ratio_min': criteria.pe_ratio_min,
            'pe_ratio_max': criteria.pe_ratio_max,
            'pb_ratio_min': criteria.pb_ratio_min,
            'pb_ratio_max': criteria.pb_ratio_max,
            'roe_min': criteria.roe_min,
            'roe_max': criteria.roe_max,
            'debt_ratio_max': criteria.debt_ratio_max,
            'industries': list(criteria.industries) if criteria.industries else None,
            'themes': list(criteria.themes) if criteria.themes else None,
            'rebalance_frequency': criteria.rebalance_frequency,
            'time_period': criteria.time_period,
            'data_period': criteria.data_period,
            'risk_level': _enum(criteria.risk_level),
            'risk_tolerance': criteria.risk_tolerance,
            'strategy_type': _enum(criteria.strategy_type),
            'technical_indicators': criteria.technical_indicators,
            'fundamental_indicators': criteria.fundamental_indicators,
            'explanation_level': criteria.explanation_level,
            'use_nlp': criteria.use_nlp,
            'nlp_query': criteria.nlp_query,
        }
        params_str = json.dumps(params_dict, sort_keys=True, default=str)
        params_hash = hashlib.md5(params_str.encode(), usedforsecurity=False).hexdigest()
        sel = pd.Timestamp(criteria.selection_date)
        return f"{strategy_id}_{sel.strftime('%Y%m%d%H%M%S')}_{params_hash}"

    @staticmethod
    def _clip_price_data_pit(df: Optional[pd.DataFrame],
                             selection_date: Any) -> pd.DataFrame:
        """PIT 硬过滤：只保留 date <= selection_date 的行。

        取数层传 end_date 只是第一道防线（回退路径的 get_data_async 可能
        忽略 end_date 按 now 取数）；返回前再按日期列/DatetimeIndex 裁剪并
        断言 max(date) <= selection_date。无可解析日期列时无法证明 PIT，
        fail-closed 返回空表，绝不把未验证数据喂给选股。
        """
        if df is None or len(df) == 0:
            return df if df is not None else pd.DataFrame()
        cutoff = pd.Timestamp(selection_date)
        date_col = next((c for c in ('datetime', 'date', 'time', 'timestamp',
                                     'trade_date') if c in df.columns), None)
        if date_col is not None:
            dates = pd.to_datetime(df[date_col], errors='coerce')
        elif isinstance(df.index, pd.DatetimeIndex):
            dates = pd.Series(df.index, index=df.index)
        else:
            logger.warning("价格数据无日期列/时间索引，无法验证 PIT，fail-closed 丢弃")
            return df.iloc[0:0]
        clipped = df[dates.notna() & (dates <= cutoff)]
        if len(clipped):
            max_date = dates.loc[clipped.index].max()
            assert max_date <= cutoff, f"PIT 泄漏: max(date)={max_date} > selection_date={cutoff}"
        return clipped

    async def _filter_stocks_by_market_cap(self, stocks: List[str],
                                         market_cap_min: Optional[float],
                                         market_cap_max: Optional[float],
                                         error_collector: ErrorCollector,
                                         criteria: Optional[StockSelectionCriteria] = None) -> List[str]:
        """根据市值筛选股票（PIT：按 criteria.selection_date 取数，禁止用 now）"""
        try:
            filtered_stocks = []

            # 批量获取股票市值数据（历史选股必须截到 selection_date）
            stock_data_batch = await self._get_stock_data_batch(stocks,
                criteria or StockSelectionCriteria(selection_date=datetime.now()), error_collector)
            
            for stock_code in stocks:
                if stock_code in stock_data_batch:
                    stock_info = stock_data_batch[stock_code]
                    price_data = stock_info.get('price_data')
                    
                    if price_data is not None and not price_data.empty:
                        # 获取最新市值数据
                        latest_data = price_data.iloc[-1]
                        # 修复：使用字典访问方式，而不是 Series.get()
                        market_cap = latest_data.get('total_market_cap', None) if isinstance(latest_data, dict) else (latest_data['total_market_cap'] if 'total_market_cap' in latest_data.index else None)
                        if isinstance(market_cap, bool) or market_cap is None:
                            continue  # 市值缺失不得以0通过max约束
                        try: market_cap=float(market_cap)
                        except (TypeError,ValueError): continue
                        if market_cap!=market_cap or abs(market_cap)==float('inf') or market_cap<=0:
                            continue
                        
                        # 检查是否符合市值范围
                        if market_cap_min and market_cap < market_cap_min:
                            continue
                        if market_cap_max and market_cap > market_cap_max:
                            continue
                        
                        filtered_stocks.append(stock_code)
            
            logger.info(f"市值筛选后保留 {len(filtered_stocks)} 只股票")
            return filtered_stocks
            
        except Exception as e:
            error_collector.add_error(
                error_type=ErrorType.CALCULATION,
                error_message="市值筛选失败",
                error_detail=str(e),
                severity=ErrorSeverity.MEDIUM
            )
            return []  # 筛选失败fail-closed,不得未筛选冒充已筛选
    
    async def _get_stock_data_batch(
        self,
        stock_codes: List[str],
        criteria: StockSelectionCriteria,
        error_collector: ErrorCollector
    ) -> Dict[str, Dict[str, Any]]:
        """批量获取股票数据（优化版 - 使用系统批量查询方法）"""
        # 设置数据获取参数
        time_range = criteria.time_period if criteria.time_period else 365
        period = criteria.data_period if criteria.data_period else "D"
        
        try:
            # 检查是否有批量获取方法
            if hasattr(self._data_manager, 'get_historical_data_batch'):
                logger.info(f"使用批量查询方法获取 {len(stock_codes)} 只股票数据")
                
                # PIT：end_date 必须截到 selection_date，历史选股不得看到
                # 选股日之后的数据（旧实现 end_date=None 直接未来函数）
                stock_data_dict = await self._data_manager.get_historical_data_batch(
                    symbols=stock_codes,
                    period=period,
                    start_date=None,
                    end_date=criteria.selection_date,
                    count=time_range
                )

                # 转换为统一格式 + 返回前 PIT 硬过滤/断言（防取数层漏截）
                stock_data = {}
                for stock_code, df in stock_data_dict.items():
                    if df is not None and not df.empty:
                        df = self._clip_price_data_pit(df, criteria.selection_date)
                        if df.empty:
                            continue
                        stock_data[stock_code] = {
                            "price_data": df,
                            "fetched_at": datetime.now()
                        }
                
                logger.info(f"成功获取 {len(stock_data)} 只股票的数据（批量查询）")
                return stock_data
            else:
                # 使用回退方案
                logger.warning("批量查询方法不可用，回退到原有实现")
                return await self._get_stock_data_batch_fallback(stock_codes, criteria, error_collector)
                
        except Exception as e:
            error_collector.add_error(
                error_type=ErrorType.DATA_FETCH,
                error_message=f"批量获取股票数据失败",
                error_detail=str(e),
                severity=ErrorSeverity.HIGH
            )
            # 回退到原有实现
            logger.warning("批量获取失败，回退到原有实现")
            return await self._get_stock_data_batch_fallback(stock_codes, criteria, error_collector)
    
    async def _get_stock_data_batch_fallback(
        self,
        stock_codes: List[str],
        criteria: StockSelectionCriteria,
        error_collector: ErrorCollector
    ) -> Dict[str, Dict[str, Any]]:
        """批量获取股票数据（回退方案 - 使用asyncio.gather并行获取）"""
        # 设置数据获取参数
        time_range = criteria.time_period if criteria.time_period else 365
        period = criteria.data_period if criteria.data_period else "D"
        
        # 创建获取任务列表
        tasks = []
        for stock_code in stock_codes:
            task = self._get_single_stock_data(stock_code, time_range, period, error_collector,
                                               end_date=criteria.selection_date)
            tasks.append((stock_code, task))
        
        # 使用asyncio.gather并行执行
        results = await asyncio.gather(*[task for _, task in tasks], return_exceptions=True)
        
        # 处理结果
        stock_data = {}
        for (stock_code, _), result in zip(tasks, results):
            if isinstance(result, Exception):
                # 错误已经在_get_single_stock_data中记录
                continue
            elif result is not None:
                stock_data[stock_code] = result
                
        logger.info(f"成功获取 {len(stock_data)} 只股票的数据（回退方案）")
        return stock_data
    
    async def _get_single_stock_data(
        self,
        stock_code: str,
        time_range: int,
        period: str,
        error_collector: ErrorCollector,
        end_date: Optional[datetime] = None
    ) -> Optional[Dict[str, Any]]:
        """获取单个股票数据（PIT：end_date=selection_date，返回前再硬过滤）"""
        try:
            # 使用UnifiedDataManager获取数据
            data_request = {
                "symbol": stock_code,
                "asset_type": AssetType.STOCK_A,
                "data_type": "kdata",
                "period": period,
                "time_range": time_range,
                "end_date": end_date,
            }

            # 异步获取数据（注：get_data_async 可能忽略 end_date 按 now
            # 取数，故下面 _clip_price_data_pit 是不可省的硬防线）
            data = await self._data_manager.get_data_async(**data_request)
            if data is not None and not data.empty:
                if end_date is not None:
                    data = self._clip_price_data_pit(data, end_date)
                    if data.empty:
                        return None
                return {
                    "price_data": data,
                    "fetched_at": datetime.now()
                }
            return None
                    
        except Exception as e:
            error_collector.add_error(
                error_type=ErrorType.DATA_FETCH,
                error_message=f"获取股票 {stock_code} 数据失败",
                error_detail=str(e),
                stock_code=stock_code,
                severity=ErrorSeverity.MEDIUM
            )
            return None
    
    async def _run_strategy(
        self,
        strategy_func,
        stock_data: Dict[str, Dict[str, Any]],
        criteria: StockSelectionCriteria,
        error_collector: ErrorCollector
    ) -> Tuple[List[str], Dict[str, float], Dict[str, Dict[str, float]]]:
        """运行选股策略
        
        Returns:
            selected_stocks: 选中的股票列表
            scores: 股票评分
            detailed_scores: 详细评分（如果策略支持）
        """
        # PE/PB/ROE/负债率过滤真执行
        stock_data = {c: d for c, d in stock_data.items()
                      if self._passes_fundamental_filters(d, criteria)}
        logger.info(f"开始执行选股策略，输入股票数量: {len(stock_data)}")
        
        # 在线程池中执行策略计算
        loop = asyncio.get_event_loop()
        try:
            result = await loop.run_in_executor(
                self._executor,
                lambda: strategy_func(stock_data, criteria)
            )
        except Exception as e:
            # 策略失败如实上抛, 不以空选股冒充 COMPLETED 成功
            logger.error(f"执行选股策略失败: {e}")
            raise
        
        # 处理不同的返回值格式
        if len(result) == 3:
            # 新格式：返回三个值
            selected_stocks, scores, detailed_scores = result
        else:
            # 旧格式：返回两个值
            selected_stocks, scores = result
            detailed_scores = {}
        
        logger.info(f"选股策略执行完成，选中股票数量: {len(selected_stocks)}")
        return selected_stocks, scores, detailed_scores
    
    def _quantitative_strategy(
        self,
        stock_data: Dict[str, Dict[str, Any]],
        criteria: StockSelectionCriteria
    ) -> Tuple[List[str], Dict[str, float], Dict[str, Dict[str, float]]]:
        """量化策略实现
        
        Returns:
            selected_stocks: 选中的股票列表
            stock_scores: 股票综合评分 {股票代码: 综合评分}
            detailed_scores: 详细评分 {股票代码: {技术评分, 动量评分, 波动性评分, 流动性评分}}
        """
        
        # 确定权重配置
        if criteria.technical_indicators:
            # 使用用户配置的权重
            weights = criteria.technical_indicators
            tech_weight = weights.get("技术指标", 0.4)
            momentum_weight = weights.get("动量指标", 0.3)
            volatility_weight = weights.get("波动性", 0.2)
            liquidity_weight = weights.get("流动性", 0.1)
        else:
            # 使用默认权重
            tech_weight = 0.4
            momentum_weight = 0.3
            volatility_weight = 0.2
            liquidity_weight = 0.1
        
        stock_scores = {}
        detailed_scores = {}
        
        data_count = 0
        skipped_count = 0
        error_count = 0
        
        for stock_code, data in stock_data.items():
            try:
                price_data = data["price_data"]
                if price_data.empty or len(price_data) < 30:
                    skipped_count += 1
                    continue
                _close = pd.to_numeric(price_data.get('close'), errors='coerce') if 'close' in price_data else None
                _vol = pd.to_numeric(price_data.get('volume'), errors='coerce') if 'volume' in price_data else None
                if _close is None or not _close.map(lambda x: x == x and abs(x) != float('inf') and x > 0).all() or (_vol is not None and not _vol.map(lambda x: x == x and abs(x) != float('inf') and x >= 0).all()):
                    skipped_count += 1
                    continue
                    
                data_count += 1
                score = 0.0
                
                tech_score = self._calculate_technical_score(price_data, criteria)
                momentum_score = self._calculate_momentum_score(price_data)
                volatility_score = self._calculate_volatility_score(price_data)
                liquidity_score = self._calculate_liquidity_score(price_data)
                _subs = [('technical', tech_score, tech_weight),
                         ('momentum', momentum_score, momentum_weight),
                         ('volatility', volatility_score, volatility_weight),
                         ('liquidity', liquidity_score, liquidity_weight)]
                _assessed = [(n, float(v), w) for n, v, w in _subs
                             if isinstance(v, (int, float)) and not isinstance(v, bool)
                             and v == v and abs(v) != float('inf')]
                _unassessed = [n for n, v, w in _subs if n not in {a[0] for a in _assessed}]
                if not _assessed:
                    skipped_count += 1
                    continue
                _wsum = sum(w for _, _, w in _assessed)
                if _wsum <= 0:
                    skipped_count += 1
                    continue
                # 未评估子项不记0分:按已评估权重归一并披露覆盖
                score = sum(v * w for _, v, w in _assessed) / _wsum
                
                # 风险调整
                if criteria.risk_level == RiskLevel.CONSERVATIVE:
                    score *= 0.9  # 保守型降低评分
                elif criteria.risk_level == RiskLevel.AGGRESSIVE:
                    score *= 1.1  # 激进型提升评分
                
                if score!=score or abs(score)==float('inf'):
                    skipped_count += 1
                    continue
                final_score = min(max(score, 0.0), 100.0)
                stock_scores[stock_code] = final_score
                
                # 保存详细评分
                detailed_scores[stock_code] = {
                    "technical_score": tech_score,
                    "momentum_score": momentum_score,
                    "volatility_score": volatility_score,
                    "liquidity_score": liquidity_score,
                    "risk_adjusted_score": final_score,
                    "unassessed": _unassessed,
                    "degraded": bool(_unassessed),
                    "score_coverage": len(_assessed) / 4.0
                }
                
            except Exception as e:
                error_count += 1
                logger.warning(f"计算股票 {stock_code} 评分失败: {e}")
                continue
        
        logger.info(f"量化策略计算完成: 处理={data_count}, 跳过={skipped_count}, 错误={error_count}, 总计={len(stock_data)}")
        
        # 选择评分最高的股票
        sorted_stocks = sorted(stock_scores.items(), key=lambda x: x[1], reverse=True)
        
        # 根据用户配置的数量选择股票
        top_n = min(criteria.max_stocks, len(sorted_stocks))
        
        selected_stocks = [stock for stock, _sc in sorted_stocks[:top_n] if _sc > 0]
        selected_scores = {stock: stock_scores[stock] for stock in selected_stocks}
        
        logger.info(f"选择评分最高的 {len(selected_stocks)} 只股票 (max_stocks={criteria.max_stocks})")
        return selected_stocks, selected_scores, detailed_scores
    
    def _calculate_technical_score(
        self,
        price_data: pd.DataFrame,
        criteria: StockSelectionCriteria
    ) -> float:
        """计算技术指标评分"""
        try:
            if price_data.empty or len(price_data) < criteria.sma_period:
                return None
                
            # 计算移动平均线
            sma_20 = price_data['close'].rolling(window=20).mean()
            sma_50 = price_data['close'].rolling(window=50).mean()
            
            # 价格相对于移动平均线的位置
            current_price = price_data['close'].iloc[-1]
            sma_20_current = sma_20.iloc[-1]
            sma_50_current = sma_50.iloc[-1]
            
            score = 0.0
            
            # 价格在移动平均线之上
            if current_price > sma_20_current:
                score += 20
            if current_price > sma_50_current:
                score += 20
            
            # 移动平均线向上趋势
            if len(sma_20) >= 2 and sma_20.iloc[-1] > sma_20.iloc[-2]:
                score += 15
            
            if len(sma_50) >= 2 and sma_50.iloc[-1] > sma_50.iloc[-2]:
                score += 15
            
            # RSI指标
            if len(price_data) >= 14:
                rsi = self._calculate_rsi(price_data['close'], 14)
                rsi_current = rsi.iloc[-1] if not rsi.empty else None
                
                # RSI缺失不补中性给分
                if rsi_current is not None and rsi_current == rsi_current and 30 <= rsi_current <= 70:
                    score += 20
                elif rsi_current is not None and rsi_current == rsi_current and 20 <= rsi_current <= 80:
                    score += 10
            
            # MACD信号
            macd_signal = self._calculate_macd_signal(price_data['close'])
            if macd_signal == "buy":
                score += 10
            
            return min(score, 100.0)
            
        except Exception as e:
            logger.warning(f"计算技术评分失败: {e}")
            return None
    
    def _calculate_momentum_score(self, price_data: pd.DataFrame) -> float:
        """计算动量评分"""
        try:
            if price_data.empty or len(price_data) < 20:
                return None
                
            # 计算不同周期的收益率
            returns_5d = price_data['close'].pct_change(5).iloc[-1]
            returns_20d = price_data['close'].pct_change(20).iloc[-1]
            returns_60d = price_data['close'].pct_change(60).iloc[-1]
            if any(v != v or abs(v) == float('inf') for v in (returns_5d, returns_20d, returns_60d)):
                return None
            
            score = 0.0
            
            # 正收益得分
            if returns_5d > 0:
                score += min(returns_5d * 100, 25)  # 最多25分
            if returns_20d > 0:
                score += min(returns_20d * 100, 25)  # 最多25分
            if returns_60d > 0:
                score += min(returns_60d * 100, 25)  # 最多25分
            
            # 动量一致性
            if returns_5d > returns_20d > returns_60d:
                score += 25
            
            return min(score, 100.0)
            
        except Exception as e:
            logger.warning(f"计算动量评分失败: {e}")
            return None
    
    def _calculate_volatility_score(self, price_data: pd.DataFrame) -> float:
        """计算波动性评分"""
        try:
            if price_data.empty or len(price_data) < 20:
                return None
                
            # 计算收益率波动性
            returns = price_data['close'].pct_change().dropna()
            volatility = returns.std() * np.sqrt(252)
            if volatility != volatility or abs(volatility) == float('inf'):
                return None
            
            score = 0.0
            
            # 适中的波动性得分最高
            if 0.15 <= volatility <= 0.35:
                score = 100  # 优秀
            elif 0.10 <= volatility < 0.15 or 0.35 < volatility <= 0.50:
                score = 75   # 良好
            elif 0.05 <= volatility < 0.10 or 0.50 < volatility <= 0.70:
                score = 50   # 一般
            else:
                score = 25   # 较差
            
            return score
            
        except Exception as e:
            logger.warning(f"计算波动性评分失败: {e}")
            return None
    
    def _calculate_liquidity_score(self, price_data: pd.DataFrame) -> float:
        """计算流动性评分"""
        try:
            if price_data.empty or 'volume' not in price_data.columns:
                return None  # 无量数据未评估,不冒充中等流动性
                
            # 计算平均成交量
            avg_volume = price_data['volume'].tail(20).mean()
            if avg_volume != avg_volume or abs(avg_volume) == float('inf'):
                return None
            
            # 根据成交量大小评分（这里使用相对评分）
            if avg_volume > price_data['volume'].quantile(0.8):
                return 100
            elif avg_volume > price_data['volume'].quantile(0.6):
                return 75
            elif avg_volume > price_data['volume'].quantile(0.4):
                return 50
            else:
                return 25
                
        except Exception as e:
            logger.warning(f"计算流动性评分失败: {e}")
            return None
    
    def _calculate_rsi(self, prices: pd.Series, period: int = 14) -> pd.Series:
        """RSI via single Wilder source (was Cutler rolling-mean variant)."""
        from core.indicators.indicators_algorithm import calc_rsi
        return calc_rsi(prices.astype('float64'), n=period)
    
    def _calculate_macd_signal(self, prices: pd.Series) -> str:
        """计算MACD信号"""
        try:
            if len(prices) < 26:
                return "hold"
                
            # 简化的MACD计算
            ema_12 = prices.ewm(span=12).mean()
            ema_26 = prices.ewm(span=26).mean()
            macd_line = ema_12 - ema_26
            
            if len(macd_line) < 9:
                return "hold"
                
            signal_line = macd_line.ewm(span=9).mean()
            
            current_macd = macd_line.iloc[-1]
            current_signal = signal_line.iloc[-1]
            
            if current_macd > current_signal:
                return "buy"
            else:
                return "sell"
                
        except Exception as e:
            logger.warning(f"计算MACD信号失败: {e}")
            return "hold"
    
    def _calculate_weights(
        self,
        selected_stocks: List[str],
        scores: Dict[str, float],
        criteria: StockSelectionCriteria
    ) -> Dict[str, float]:
        """计算权重分配"""
        if not selected_stocks:
            return {}
        
        # 只对正分归一:全零不编造等权,负分不反向加权
        _pos = {s: float(scores[s]) for s in selected_stocks
                if isinstance(scores.get(s), (int, float)) and not isinstance(scores.get(s), bool)
                and scores[s] == scores[s] and abs(scores[s]) != float('inf') and scores[s] > 0}
        if not _pos:
            return {}
        total_score = sum(_pos.values())
        weights = {stock: _pos.get(stock, 0.0) / total_score
                   for stock in selected_stocks}
        
        # 根据风险等级调整权重分散度
        if criteria.risk_level == RiskLevel.CONSERVATIVE:
            # 保守型：更均匀的权重分布
            _pos_stocks = [s for s in selected_stocks if weights[s] > 0]
            avg_weight = 1.0 / len(_pos_stocks)
            for stock in _pos_stocks:
                weights[stock] = (weights[stock] + avg_weight) / 2
        
        return weights
    
    async def _generate_explanations(
        self,
        result: StockSelectionResult,
        criteria: StockSelectionCriteria,
        error_collector: ErrorCollector
    ) -> List[SelectionExplanation]:
        """生成选股解释（优化版 - 使用批量数据获取 + asyncio.gather并行生成）"""
        
        # 使用AIExplainabilityService生成解释
        if self._explainability_service:
            # 批量获取所有股票的数据
            stock_data_batch = await self._get_stock_data_batch_for_explanation(
                result.selected_stocks, criteria, error_collector
            )
            
            # 创建并行任务列表
            tasks = [
                self._generate_explanation_with_service(stock_code, result, stock_data_batch)
                for stock_code in result.selected_stocks
            ]
            
            # 使用asyncio.gather并行执行
            task_results = await asyncio.gather(*tasks, return_exceptions=True)
            
            # 处理结果
            explanations = []
            for stock_code, task_result in zip(result.selected_stocks, task_results):
                if isinstance(task_result, Exception):
                    # 错误处理
                    error_collector.add_error(
                        error_type=ErrorType.EXPLANATION,
                        error_message=f"生成股票 {stock_code} 解释失败",
                        error_detail=str(task_result),
                        stock_code=stock_code,
                        severity=ErrorSeverity.MEDIUM
                    )
                    # 回退到原有实现
                    try:
                        explanation = await self._generate_single_explanation(stock_code, result)
                        explanations.append(explanation)
                    except Exception as fallback_error:
                        error_collector.add_error(
                            error_type=ErrorType.EXPLANATION,
                            error_message=f"回退解释生成失败: {stock_code}",
                            error_detail=str(fallback_error),
                            stock_code=stock_code,
                            severity=ErrorSeverity.MEDIUM
                        )
                        continue
                else:
                    explanations.append(task_result)
        else:
            # 回退到原有实现（也可以并行化）
            # 批量获取所有股票的数据
            stock_data_batch = await self._get_stock_data_batch_for_explanation(
                result.selected_stocks, criteria, error_collector
            )
            
            tasks = [
                self._generate_single_explanation(stock_code, result, stock_data_batch)
                for stock_code in result.selected_stocks
            ]
            task_results = await asyncio.gather(*tasks, return_exceptions=True)
            
            # 处理结果
            explanations = []
            for stock_code, task_result in zip(result.selected_stocks, task_results):
                if isinstance(task_result, Exception):
                    # 错误处理
                    error_collector.add_error(
                        error_type=ErrorType.EXPLANATION,
                        error_message=f"生成股票 {stock_code} 解释失败",
                        error_detail=str(task_result),
                        stock_code=stock_code,
                        severity=ErrorSeverity.MEDIUM
                    )
                    continue
                else:
                    explanations.append(task_result)
        
        return explanations
    
    async def _get_stock_data_batch_for_explanation(
        self,
        stock_codes: List[str],
        criteria: StockSelectionCriteria,
        error_collector: ErrorCollector
    ) -> Dict[str, Dict[str, Any]]:
        """批量获取用于解释的股票数据（使用批量查询方法）"""
        # PIT：解释也只能用 selection_date 前数据（旧实现用 now() 会把
        # 未来行情写进历史选股解释）；end_date 须在分支外定义供回退路径用
        end_date = criteria.selection_date if criteria is not None else datetime.now()
        start_date = end_date - timedelta(days=365)
        try:
            # 检查是否有批量查询方法
            if hasattr(self._data_manager, 'get_historical_data_batch'):
                logger.info(f"使用批量查询方法获取 {len(stock_codes)} 只股票数据用于解释生成")

                # 使用UnifiedDataManager的批量查询方法（直接从数据库查询）
                period = criteria.data_period if criteria is not None and criteria.data_period else "D"
                stock_data_dict = await self._data_manager.get_historical_data_batch(
                    symbols=stock_codes,
                    period=period,
                    start_date=start_date,
                    end_date=end_date,
                    count=365
                )
                
                # 批量获取基本面数据
                fundamental_data_dict = {}
                try:
                    if hasattr(self._data_manager, 'get_fundamental_data_batch'):
                        fundamental_data_dict = self._data_manager.get_fundamental_data_batch(
                            stock_codes, AssetType.STOCK_A
                        )
                    else:
                        # 回退到逐个获取
                        for stock_code in stock_codes:
                            try:
                                fundamental = await self._data_manager.get_fundamental_data(stock_code)
                                fundamental_data_dict[stock_code] = fundamental
                            except Exception as e:
                                logger.warning(f"获取股票 {stock_code} 基本面数据失败: {e}")
                                fundamental_data_dict[stock_code] = {}
                except Exception as e:
                    logger.warning(f"批量获取基本面数据失败: {e}")
                # _error失败项不塞进fundamental_data喂解释生成,剔除并计数
                _fd_err = [c for c, v in fundamental_data_dict.items()
                           if isinstance(v, dict) and v.get('_error')]
                for _c in _fd_err:
                    fundamental_data_dict[_c] = {}
                if _fd_err:
                    logger.warning(f"基本面失败项剔除 {len(_fd_err)} 只: {_fd_err[:5]}")
                
                # 转换为统一格式
                stock_data = {}
                for stock_code, df in stock_data_dict.items():
                    if df is not None and not df.empty:
                        df = self._clip_price_data_pit(df, end_date)
                        if df.empty:
                            continue
                        # 计算技术指标
                        technical_indicators = {}
                        try:
                            # 计算RSI
                            if len(df) >= 14:
                                delta = df['close'].diff()
                                gain = (delta.where(delta > 0, 0)).rolling(window=14).mean()
                                loss = (-delta.where(delta < 0, 0)).rolling(window=14).mean()
                                rs = gain / loss
                                rsi = 100 - (100 / (1 + rs))
                                technical_indicators['rsi'] = float(rsi.iloc[-1]) if not rsi.empty else None
                            
                            # 计算MACD
                            if len(df) >= 26:
                                ema_12 = df['close'].ewm(span=12).mean()
                                ema_26 = df['close'].ewm(span=26).mean()
                                macd_line = ema_12 - ema_26
                                if len(macd_line) >= 9:
                                    signal_line = macd_line.ewm(span=9).mean()
                                    technical_indicators['macd'] = float(macd_line.iloc[-1]) if not macd_line.empty else None
                                    technical_indicators['macd_signal'] = float(signal_line.iloc[-1]) if not signal_line.empty else None
                            
                            # 计算移动平均线
                            if len(df) >= 20:
                                technical_indicators['ma5'] = float(df['close'].rolling(window=5).mean().iloc[-1])
                                technical_indicators['ma10'] = float(df['close'].rolling(window=10).mean().iloc[-1])
                                technical_indicators['ma20'] = float(df['close'].rolling(window=20).mean().iloc[-1])
                            if len(df) >= 50:
                                technical_indicators['ma50'] = float(df['close'].rolling(window=50).mean().iloc[-1])
                            
                            # 计算布林带
                            if len(df) >= 20:
                                sma_20 = df['close'].rolling(window=20).mean()
                                std_20 = df['close'].rolling(window=20).std()
                                technical_indicators['boll_upper'] = float(sma_20.iloc[-1] + 2 * std_20.iloc[-1])
                                technical_indicators['boll_middle'] = float(sma_20.iloc[-1])
                                technical_indicators['boll_lower'] = float(sma_20.iloc[-1] - 2 * std_20.iloc[-1])
                            
                            logger.debug(f"成功计算股票 {stock_code} 的技术指标: {len(technical_indicators)} 个")
                        except Exception as e:
                            logger.warning(f"计算股票 {stock_code} 技术指标失败: {e}")
                        
                        stock_data[stock_code] = {
                            'price_data': df,
                            'fundamental_data': fundamental_data_dict.get(stock_code, {}),
                            'technical_indicators': technical_indicators
                        }
                
                logger.info(f"成功获取 {len(stock_data)} 只股票的数据用于解释生成（批量查询）")
                return stock_data
            else:
                # 回退到逐个获取
                logger.warning("批量查询方法不可用，回退到逐个获取")
                stock_data = {}
                period = criteria.data_period if criteria is not None and criteria.data_period else "D"
                for stock_code in stock_codes:
                    try:
                        data_request = {
                            "symbol": stock_code,
                            "asset_type": AssetType.STOCK_A,
                            "data_type": "kdata",
                            "period": period,
                            "time_range": 365,
                            "end_date": end_date,
                        }
                        price_data = await self._data_manager.get_data_async(**data_request)
                        if price_data is not None and not price_data.empty:
                            price_data = self._clip_price_data_pit(price_data, end_date)
                        if price_data is not None and not price_data.empty:
                            # 获取基本面数据
                            try:
                                fundamental = await self._data_manager.get_fundamental_data(stock_code)
                            except Exception as e:
                                logger.warning(f"获取股票 {stock_code} 基本面数据失败: {e}")
                                fundamental = {}
                            
                            # 计算技术指标
                            technical_indicators = {}
                            try:
                                # 计算RSI
                                if len(price_data) >= 14:
                                    delta = price_data['close'].diff()
                                    gain = (delta.where(delta > 0, 0)).rolling(window=14).mean()
                                    loss = (-delta.where(delta < 0, 0)).rolling(window=14).mean()
                                    rs = gain / loss
                                    rsi = 100 - (100 / (1 + rs))
                                    technical_indicators['rsi'] = float(rsi.iloc[-1]) if not rsi.empty else None
                                
                                # 计算MACD
                                if len(price_data) >= 26:
                                    ema_12 = price_data['close'].ewm(span=12).mean()
                                    ema_26 = price_data['close'].ewm(span=26).mean()
                                    macd_line = ema_12 - ema_26
                                    if len(macd_line) >= 9:
                                        signal_line = macd_line.ewm(span=9).mean()
                                        technical_indicators['macd'] = float(macd_line.iloc[-1]) if not macd_line.empty else None
                                        technical_indicators['macd_signal'] = float(signal_line.iloc[-1]) if not signal_line.empty else None
                                
                                # 计算移动平均线
                                if len(price_data) >= 20:
                                    technical_indicators['ma5'] = float(price_data['close'].rolling(window=5).mean().iloc[-1])
                                    technical_indicators['ma10'] = float(price_data['close'].rolling(window=10).mean().iloc[-1])
                                    technical_indicators['ma20'] = float(price_data['close'].rolling(window=20).mean().iloc[-1])
                                if len(price_data) >= 50:
                                    technical_indicators['ma50'] = float(price_data['close'].rolling(window=50).mean().iloc[-1])
                                
                                # 计算布林带
                                if len(price_data) >= 20:
                                    sma_20 = price_data['close'].rolling(window=20).mean()
                                    std_20 = price_data['close'].rolling(window=20).std()
                                    technical_indicators['boll_upper'] = float(sma_20.iloc[-1] + 2 * std_20.iloc[-1])
                                    technical_indicators['boll_middle'] = float(sma_20.iloc[-1])
                                    technical_indicators['boll_lower'] = float(sma_20.iloc[-1] - 2 * std_20.iloc[-1])
                                
                                logger.debug(f"成功计算股票 {stock_code} 的技术指标: {len(technical_indicators)} 个")
                            except Exception as e:
                                logger.warning(f"计算股票 {stock_code} 技术指标失败: {e}")
                            
                            stock_data[stock_code] = {
                                'price_data': price_data,
                                'fundamental_data': fundamental,
                                'technical_indicators': technical_indicators
                            }
                    except Exception as e:
                        logger.warning(f"获取股票 {stock_code} 数据失败: {e}")
                return stock_data
            
        except Exception as e:
            error_collector.add_error(
                error_type=ErrorType.DATA_FETCH,
                error_message=f"批量获取股票数据失败",
                error_detail=str(e),
                severity=ErrorSeverity.HIGH
            )
            # 回退到逐个获取
            logger.warning("批量获取失败，回退到逐个获取")
            stock_data = {}
            for stock_code in stock_codes:
                try:
                    _end = criteria.selection_date if criteria is not None else datetime.now()
                    data_request = {
                        "symbol": stock_code,
                        "asset_type": AssetType.STOCK_A,
                        "data_type": "kdata",
                        "period": "D",
                        "time_range": 365,
                        "end_date": _end,
                    }
                    price_data = await self._data_manager.get_data_async(**data_request)
                    if price_data is not None and not price_data.empty:
                        price_data = self._clip_price_data_pit(price_data, _end)
                    if price_data is not None and not price_data.empty:
                        # 获取基本面数据
                        try:
                            fundamental = await self._data_manager.get_fundamental_data(stock_code)
                        except Exception as e:
                            logger.warning(f"获取股票 {stock_code} 基本面数据失败: {e}")
                            fundamental = {}
                        
                        stock_data[stock_code] = {
                            'price_data': price_data,
                            'fundamental_data': fundamental
                        }
                except Exception as e:
                    logger.warning(f"获取股票 {stock_code} 数据失败: {e}")
            return stock_data
    
    async def _generate_explanation_with_service(
        self,
        stock_code: str,
        result: StockSelectionResult,
        stock_data_batch: Dict[str, Dict[str, Any]]
    ) -> SelectionExplanation:
        """使用AIExplainabilityService生成解释"""
        try:
            from .ai_explainability_service import ExplanationLevel
            
            # 从批量数据中获取股票数据
            stock_data_info = stock_data_batch.get(stock_code)
            
            # 如果批量数据中没有，回退到单独获取
            if stock_data_info is None:
                price_data = await self._get_stock_data_for_explanation(stock_code, end_date=result.selection_date)
                fundamental_data = {}
                try:
                    fundamental = await self._data_manager.get_fundamental_data(stock_code)
                    if fundamental:
                        if 'pe_ratio' in fundamental:
                            fundamental_data['PE_RATIO'] = float(fundamental['pe_ratio'])
                        if 'pb_ratio' in fundamental:
                            fundamental_data['PB_RATIO'] = float(fundamental['pb_ratio'])
                        if 'roe' in fundamental:
                            fundamental_data['ROE'] = float(fundamental['roe'])
                        if 'debt_ratio' in fundamental:
                            fundamental_data['DEBT_RATIO'] = float(fundamental['debt_ratio'])
                except Exception as e:
                    logger.warning(f"获取股票 {stock_code} 基本面数据失败: {e}")
            else:
                price_data = stock_data_info.get('price_data')
                fundamental_data_raw = stock_data_info.get('fundamental_data', {})
                
                # 转换基本面数据
                fundamental_data = {}
                if fundamental_data_raw:
                    if 'pe_ratio' in fundamental_data_raw:
                        fundamental_data['PE_RATIO'] = float(fundamental_data_raw['pe_ratio'])
                    if 'pb_ratio' in fundamental_data_raw:
                        fundamental_data['PB_RATIO'] = float(fundamental_data_raw['pb_ratio'])
                    if 'roe' in fundamental_data_raw:
                        fundamental_data['ROE'] = float(fundamental_data_raw['roe'])
                    if 'debt_ratio' in fundamental_data_raw:
                        fundamental_data['DEBT_RATIO'] = float(fundamental_data_raw['debt_ratio'])
            
            # 计算技术指标
            indicator_data = {}
            if price_data is not None and not price_data.empty:
                # RSI
                rsi = self._calculate_rsi(price_data['close'], 14)
                if not rsi.empty:
                    indicator_data['RSI'] = float(rsi.iloc[-1])
                
                # MACD
                macd_signal = self._calculate_macd_signal(price_data['close'])
                indicator_data['MACD'] = macd_signal
                
                # SMA
                sma_20 = price_data['close'].rolling(window=20).mean()
                if not sma_20.empty:
                    sma_20_current = float(sma_20.iloc[-1])
                    current_price = float(price_data['close'].iloc[-1])
                    indicator_data['SMA_20'] = round(current_price / sma_20_current, 2) if sma_20_current > 0 else 0
                
                # 成交量比率
                if 'volume' in price_data.columns:
                    avg_volume = price_data['volume'].tail(20).mean()
                    if avg_volume != avg_volume or abs(avg_volume) == float('inf'):
                        avg_volume = 0
                    current_volume = float(price_data['volume'].iloc[-1])
                    indicator_data['Volume_Ratio'] = round(current_volume / avg_volume, 2) if avg_volume > 0 else 0
                
                # 价格趋势
                if len(price_data) >= 5:
                    price_change = (price_data['close'].iloc[-1] - price_data['close'].iloc[-5]) / price_data['close'].iloc[-5]
                    indicator_data['price_trend'] = "up" if price_change > 0 else "down"
                
                # 成交量趋势
                if 'volume' in price_data.columns and len(price_data) >= 5:
                    volume_change = (price_data['volume'].iloc[-1] - price_data['volume'].iloc[-5]) / price_data['volume'].iloc[-5]
                    indicator_data['volume_trend'] = "increasing" if volume_change > 0 else "decreasing"
            
            # 构建股票数据
            stock_data = {
                'name': stock_code,
                'price_data': price_data,
                'indicators': indicator_data,
                'fundamentals': fundamental_data
            }
            
            # 构建选股数据
            selection_data = {
                'score': result.stock_scores.get(stock_code),
                'criteria': asdict(result.criteria),
                'strategy': result.strategy_id,
                'selection_date': result.selection_date
            }
            
            # 确定解释级别
            explanation_level_map = {
                "simple": ExplanationLevel.SIMPLE,
                "detailed": ExplanationLevel.DETAILED,
                "technical": ExplanationLevel.TECHNICAL
            }
            explanation_level = explanation_level_map.get(
                getattr(result.criteria, 'explanation_level', 'detailed'),
                ExplanationLevel.DETAILED
            )
            
            # 调用AIExplainabilityService
            # selection_result_id 格式为 {result_id}_{stock_code}
            selection_result_id = f"{result.result_id}_{stock_code}"
            explanation_data = self._explainability_service.generate_explanation(
                stock_code=stock_code,
                stock_data=stock_data,
                selection_data=selection_data,
                explanation_level=explanation_level,
                selection_result_id=selection_result_id
            )
            
            # 转换为SelectionExplanation
            return self._convert_to_selection_explanation(explanation_data)
            
        except Exception as e:
            logger.error(f"使用AIExplainabilityService生成解释失败: {e}")
            raise
    
    async def _get_stock_data_for_explanation(self, stock_code: str,
                                              end_date: Optional[datetime] = None) -> Dict[str, Any]:
        """获取用于解释的股票数据（PIT：截到 selection_date）"""
        try:
            data_request = {
                "symbol": stock_code,
                "asset_type": AssetType.STOCK_A,
                "data_type": "kdata",
                "period": "D",
                "time_range": 365,
                "end_date": end_date,
            }

            price_data = await self._data_manager.get_data_async(**data_request)
            if price_data is not None and not price_data.empty and end_date is not None:
                price_data = self._clip_price_data_pit(price_data, end_date)
            
            # 计算技术指标
            indicator_data = {}
            if price_data is not None and not price_data.empty:
                # RSI
                rsi = self._calculate_rsi(price_data['close'], 14)
                if not rsi.empty:
                    indicator_data['RSI'] = float(rsi.iloc[-1])
                
                # MACD
                macd_signal = self._calculate_macd_signal(price_data['close'])
                indicator_data['MACD'] = macd_signal
                
                # SMA
                sma_20 = price_data['close'].rolling(window=20).mean()
                if not sma_20.empty:
                    sma_20_current = float(sma_20.iloc[-1])
                    current_price = float(price_data['close'].iloc[-1])
                    indicator_data['SMA_20'] = round(current_price / sma_20_current, 2) if sma_20_current > 0 else 0
                
                # 成交量比率
                if 'volume' in price_data.columns:
                    avg_volume = price_data['volume'].tail(20).mean()
                    if avg_volume != avg_volume or abs(avg_volume) == float('inf'):
                        avg_volume = 0
                    current_volume = float(price_data['volume'].iloc[-1])
                    indicator_data['Volume_Ratio'] = round(current_volume / avg_volume, 2) if avg_volume > 0 else 0
                
                # 价格趋势
                if len(price_data) >= 5:
                    price_change = (price_data['close'].iloc[-1] - price_data['close'].iloc[-5]) / price_data['close'].iloc[-5]
                    indicator_data['price_trend'] = "up" if price_change > 0 else "down"
                
                # 成交量趋势
                if 'volume' in price_data.columns and len(price_data) >= 5:
                    volume_change = (price_data['volume'].iloc[-1] - price_data['volume'].iloc[-5]) / price_data['volume'].iloc[-5]
                    indicator_data['volume_trend'] = "increasing" if volume_change > 0 else "decreasing"
            
            # 获取基本面数据
            fundamental_data = {}
            try:
                fundamental = await self._data_manager.get_fundamental_data(stock_code)
                if fundamental:
                    if 'pe_ratio' in fundamental:
                        fundamental_data['PE_RATIO'] = float(fundamental['pe_ratio'])
                    if 'pb_ratio' in fundamental:
                        fundamental_data['PB_RATIO'] = float(fundamental['pb_ratio'])
                    if 'roe' in fundamental:
                        fundamental_data['ROE'] = float(fundamental['roe'])
                    if 'debt_ratio' in fundamental:
                        fundamental_data['DEBT_RATIO'] = float(fundamental['debt_ratio'])
            except Exception as e:
                logger.warning(f"获取股票 {stock_code} 基本面数据失败: {e}")
            
            return {
                'name': stock_code,
                'price_data': price_data,
                'indicators': indicator_data,
                'fundamentals': fundamental_data
            }
            
        except Exception as e:
            logger.error(f"获取股票 {stock_code} 数据失败: {e}")
            return {
                'name': stock_code,
                'price_data': None,
                'indicators': {},
                'fundamentals': {}
            }
    
    def _convert_to_selection_explanation(
        self,
        explanation_data
    ) -> SelectionExplanation:
        """转换解释数据为SelectionExplanation"""
        try:
            # 提取因子贡献
            key_indicators = {}
            technical_signals = {}
            fundamental_signals = {}
            
            for factor in explanation_data.factors:
                factor_name = factor.factor_name
                factor_value = factor.value
                
                key_indicators[factor_name] = factor_value
                
                if factor.category.value == 'technical':
                    technical_signals[factor_name] = {
                        'value': factor_value,
                        'contribution': factor.contribution_score,
                        'importance_rank': factor.importance_rank,
                        'weight': factor.weight
                    }
                elif factor.category.value == 'fundamental':
                    fundamental_signals[factor_name] = {
                        'value': factor_value,
                        'contribution': factor.contribution_score,
                        'importance_rank': factor.importance_rank,
                        'weight': factor.weight
                    }
            
            # 风险评估
            risk_assessment = {
                'overall_risk': 'moderate',
                'volatility': 'moderate',
                'liquidity': 'good'
            }
            
            # 推荐强度
            if explanation_data.confidence_score >= 0.8:
                recommendation_strength = "strong"
            elif explanation_data.confidence_score >= 0.6:
                recommendation_strength = "moderate"
            else:
                recommendation_strength = "weak"
            
            return SelectionExplanation(
                stock_code=explanation_data.stock_code,
                selection_reason=explanation_data.summary_text,
                score=explanation_data.selection_score,
                key_indicators=key_indicators,
                technical_signals=technical_signals,
                fundamental_signals=fundamental_signals,
                risk_assessment=risk_assessment,
                recommendation_strength=recommendation_strength
            )
            
        except Exception as e:
            logger.error(f"转换解释数据失败: {e}")
            raise

    
    async def _generate_single_explanation(
        self,
        stock_code: str,
        result: StockSelectionResult,
        stock_data_batch: Dict[str, Dict[str, Any]]
    ) -> SelectionExplanation:
        """生成单个股票的选股解释"""
        
        score = result.stock_scores.get(stock_code, 0.0)
        
        # 生成选股原因
        if score >= 80:
            reason = f"技术指标表现优秀，综合评分{score:.1f}分"
            strength = "strong"
        elif score >= 60:
            reason = f"技术指标表现良好，综合评分{score:.1f}分"
            strength = "moderate"
        else:
            reason = f"符合基本选股条件，综合评分{score:.1f}分"
            strength = "weak"
        
        # 获取股票数据
        key_indicators = {}
        technical_signals = {}
        fundamental_signals = {}
        
        try:
            # 从批量数据中获取股票数据
            stock_data_info = stock_data_batch.get(stock_code)
            
            # 如果批量数据中没有，回退到单独获取
            if stock_data_info is None:
                data_request = {
                    "symbol": stock_code,
                    "asset_type": AssetType.STOCK_A,
                    "data_type": "kdata",
                    "period": "D",
                    "time_range": 365,
                    "end_date": result.selection_date,
                }
                price_data = await self._data_manager.get_data_async(**data_request)
                if price_data is not None and not price_data.empty:
                    price_data = self._clip_price_data_pit(price_data, result.selection_date)
                fundamental_data = {}
                try:
                    fundamental = await self._data_manager.get_fundamental_data(stock_code)
                    if fundamental:
                        if 'pe_ratio' in fundamental:
                            fundamental_data['PE_RATIO'] = float(fundamental['pe_ratio'])
                        if 'pb_ratio' in fundamental:
                            fundamental_data['PB_RATIO'] = float(fundamental['pb_ratio'])
                        if 'roe' in fundamental:
                            fundamental_data['ROE'] = float(fundamental['roe'])
                        if 'debt_ratio' in fundamental:
                            fundamental_data['DEBT_RATIO'] = float(fundamental['debt_ratio'])
                except Exception as e:
                    logger.warning(f"获取股票 {stock_code} 基本面数据失败: {e}")
            else:
                price_data = stock_data_info.get('price_data')
                fundamental_data_raw = stock_data_info.get('fundamental_data', {})
                
                # 转换基本面数据
                fundamental_data = {}
                if fundamental_data_raw:
                    if 'pe_ratio' in fundamental_data_raw:
                        fundamental_data['PE_RATIO'] = float(fundamental_data_raw['pe_ratio'])
                    if 'pb_ratio' in fundamental_data_raw:
                        fundamental_data['PB_RATIO'] = float(fundamental_data_raw['pb_ratio'])
                    if 'roe' in fundamental_data_raw:
                        fundamental_data['ROE'] = float(fundamental_data_raw['roe'])
                    if 'debt_ratio' in fundamental_data_raw:
                        fundamental_data['DEBT_RATIO'] = float(fundamental_data_raw['debt_ratio'])
            
            if price_data is not None and not price_data.empty:
                # 计算真实的技术指标
                # RSI
                rsi = self._calculate_rsi(price_data['close'], 14)
                if not rsi.empty:
                    key_indicators["RSI"] = float(rsi.iloc[-1])
                
                # MACD
                macd_signal = self._calculate_macd_signal(price_data['close'])
                technical_signals["macd_signal"] = macd_signal
                
                # SMA
                sma_20 = price_data['close'].rolling(window=20).mean()
                if not sma_20.empty:
                    sma_20_current = float(sma_20.iloc[-1])
                    current_price = float(price_data['close'].iloc[-1])
                    key_indicators["SMA_20"] = round(current_price / sma_20_current, 2) if sma_20_current > 0 else 0
                
                # 成交量比率
                if 'volume' in price_data.columns:
                    avg_volume = price_data['volume'].tail(20).mean()
                    if avg_volume != avg_volume or abs(avg_volume) == float('inf'):
                        avg_volume = 0
                    current_volume = float(price_data['volume'].iloc[-1])
                    key_indicators["Volume_Ratio"] = round(current_volume / avg_volume, 2) if avg_volume > 0 else 0
                
                # 价格趋势
                if len(price_data) >= 5 and price_data['close'].iloc[-5]:
                    price_change = (price_data['close'].iloc[-1] - price_data['close'].iloc[-5]) / price_data['close'].iloc[-5]
                    technical_signals["price_trend"] = "up" if price_change > 0 else "down" if price_change < 0 else "flat"
                else:
                    technical_signals["price_trend"] = "unknown"
                
                # 成交量趋势
                if 'volume' in price_data.columns and len(price_data) >= 5 and price_data['volume'].iloc[-5]:
                    volume_change = (price_data['volume'].iloc[-1] - price_data['volume'].iloc[-5]) / price_data['volume'].iloc[-5]
                    technical_signals["volume_trend"] = "increasing" if volume_change > 0 else "decreasing" if volume_change < 0 else "flat"
                else:
                    technical_signals["volume_trend"] = "unknown"
                
                # 支撑位和阻力位
                if len(price_data) >= 20:
                    recent_low = price_data['close'].tail(20).min()
                    recent_high = price_data['close'].tail(20).max()
                    current_price = float(price_data['close'].iloc[-1])
                    
                    distance_to_low = (current_price - recent_low) / recent_low if recent_low > 0 else 0
                    distance_to_high = (recent_high - current_price) / recent_high if recent_high > 0 else 0
                    
                    if distance_to_low < 0.05:
                        technical_signals["support_level"] = "strong"
                    elif distance_to_low < 0.10:
                        technical_signals["support_level"] = "moderate"
                    else:
                        technical_signals["support_level"] = "weak"
                    
                    if distance_to_high < 0.05:
                        technical_signals["resistance_level"] = "strong"
                    elif distance_to_high < 0.10:
                        technical_signals["resistance_level"] = "moderate"
                    else:
                        technical_signals["resistance_level"] = "weak"
                else:
                    technical_signals["support_level"] = "unknown"
                    technical_signals["resistance_level"] = "unknown"
            
            # 使用批量获取的基本面数据
            if fundamental_data:
                if 'PE_RATIO' in fundamental_data:
                    fundamental_signals["pe_ratio"] = fundamental_data['PE_RATIO']
                if 'PB_RATIO' in fundamental_data:
                    fundamental_signals["pb_ratio"] = fundamental_data['PB_RATIO']
                if 'ROE' in fundamental_data:
                    fundamental_signals["roe"] = fundamental_data['ROE']
                if 'DEBT_RATIO' in fundamental_data:
                    fundamental_signals["debt_ratio"] = fundamental_data['DEBT_RATIO']
                
        except Exception as e:
            logger.warning(f"获取股票 {stock_code} 技术指标失败: {e}")
        
        # 无数据不编造中性指标/风险:缺失=None/unknown
        for _k in ("RSI", "MACD", "SMA_20", "Volume_Ratio"):
            key_indicators.setdefault(_k, None)
        for _k in ("price_trend", "volume_trend", "support_level", "resistance_level"):
            technical_signals.setdefault(_k, "unknown")
        for _k in ("pe_ratio", "pb_ratio", "roe", "debt_ratio"):
            fundamental_signals.setdefault(_k, None)
        risk_assessment = {
            "volatility": "unknown",
            "liquidity": "unknown",
            "sector_risk": "unknown",
            "overall_risk": result.criteria.risk_level.value
        }
        
        # 计算波动性
        try:
            if price_data is not None and not price_data.empty and len(price_data) >= 20:
                returns = price_data['close'].pct_change().dropna()
                volatility = returns.std() * np.sqrt(252)
                
                if volatility < 0.15:
                    risk_assessment["volatility"] = "low"
                elif volatility < 0.35:
                    risk_assessment["volatility"] = "moderate"
                else:
                    risk_assessment["volatility"] = "high"
        except Exception as e:
            logger.warning(f"波动率风险评估失败 {stock_code}，标 unknown: {e}")
        
        # 计算流动性
        try:
            if key_indicators.get("Volume_Ratio", 0) > 0:
                if key_indicators["Volume_Ratio"] >= 1.5:
                    risk_assessment["liquidity"] = "excellent"
                elif key_indicators["Volume_Ratio"] >= 1.0:
                    risk_assessment["liquidity"] = "good"
                else:
                    risk_assessment["liquidity"] = "moderate"
        except Exception as e:
            logger.warning(f"流动性风险评估失败 {stock_code}，标 unknown: {e}")
        
        return SelectionExplanation(
            stock_code=stock_code,
            selection_reason=reason,
            score=score,
            key_indicators=key_indicators,
            technical_signals=technical_signals,
            fundamental_signals=fundamental_signals,
            risk_assessment=risk_assessment,
            recommendation_strength=strength
        )
    
    async def _generate_overall_explanation(
        self,
        result: StockSelectionResult
    ) -> str:
        """生成整体解释"""
        stock_count = len(result.selected_stocks)
        avg_score = np.mean(list(result.stock_scores.values())) if result.stock_scores else 0
        
        strategy_desc = {
            SelectionStrategy.MOMENTUM_BASED: "动量策略",
            SelectionStrategy.VALUE_BASED: "价值策略",
            SelectionStrategy.GROWTH_BASED: "成长策略",
            SelectionStrategy.QUALITY_BASED: "质量策略",
            SelectionStrategy.TECH_ANALYSIS: "技术分析策略",
            SelectionStrategy.QUANTITATIVE: "量化策略",
            SelectionStrategy.HYBRID: "混合策略"
        }
        
        strategy_name = strategy_desc.get(result.criteria.strategy_type, "量化策略")
        risk_name = result.criteria.risk_level.value
        
        explanation = f"""
本次选股采用{strategy_name}，风险偏好为{risk_name}。
共选出{stock_count}只股票，平均评分{avg_score:.1f}分。
选股主要基于技术指标分析、动量分析、波动性评估和流动性分析。
        """.strip()
        
        return explanation
    
    async def _calculate_portfolio_metrics(
        self,
        result: StockSelectionResult
    ) -> Dict[str, Any]:
        """计算组合指标"""
        if not result.selected_stocks:
            return {}
        
        weights = list(result.weights.values())
        
        metrics = {
            "stock_count": len(result.selected_stocks),
            "total_weight": sum(weights),
            "weight_concentration": max(weights) if weights else 0,
            "average_score": np.mean(list(result.stock_scores.values())),
            "score_std": np.std(list(result.stock_scores.values())),
            "top_weight_stock": result.selected_stocks[0] if result.selected_stocks else None,
            "top_weight": max(weights) if weights else 0
        }
        
        return metrics
    
    async def _save_strategy_to_db(self, strategy_data: Dict[str, Any]):
        """保存策略到数据库"""
        try:
            # 使用DatabaseService的save_ai_strategy方法
            if hasattr(self._database_service, 'save_ai_strategy'):
                _r = await self._database_service.save_ai_strategy(strategy_data)
            else:
                _r = await self._database_service.save_data('ai_strategies', strategy_data)
            from core.bool_parsing import receipt_ok as _rok37c
            if not _rok37c(_r, none_ok=True):
                raise RuntimeError('save_ai_strategy 回执非成功,未落盘')
            logger.info(f"策略保存成功: {strategy_data['strategy_id']}")
            return True
        except Exception as e:
            logger.error(f"保存策略到数据库失败: {e}")
            raise
            raise
    
    @staticmethod
    def _finite_or_zero(v):
        if isinstance(v, bool) or v is None:
            return 0.0
        try:
            f=float(v)
        except (TypeError,ValueError):
            return 0.0
        return f if f==f and abs(f)!=float('inf') else 0.0

    def _validate_selection_criteria(self, criteria: StockSelectionCriteria) -> None:
        """验证选股标准
        
        Args:
            criteria: 选股标准
            
        Raises:
            ValueError: 参数验证失败
        """
        # 有限性门: NaN/Inf/bool 不得绕过范围校验(比较恒False)
        for _f in ('max_stocks','time_period','sma_period','market_cap_min','market_cap_max',
                   'pe_ratio_min','pe_ratio_max','pb_ratio_min','pb_ratio_max','roe_min','roe_max',
                   'debt_ratio_max','rsi_min','rsi_max','volume_threshold'):
            _v=getattr(criteria,_f,None)
            if _v is None: continue
            if isinstance(_v,bool):
                raise ValueError(f"{_f} 不得为bool")
            try: _fv=float(_v)
            except (TypeError,ValueError): raise ValueError(f"{_f} 必须为数值")
            if _fv!=_fv or abs(_fv)==float('inf'):
                raise ValueError(f"{_f} 必须为有限数值")
        for _d in (criteria.technical_indicators or {}, criteria.fundamental_indicators or {}):
            if not isinstance(_d, dict):
                raise ValueError("指标权重必须为dict")
            for _k,_v in _d.items():
                if isinstance(_v,bool):
                    raise ValueError(f"权重 {_k} 不得为bool")
                try: _fv=float(_v)
                except (TypeError,ValueError): raise ValueError(f"权重 {_k} 必须为数值")
                if _fv!=_fv or abs(_fv)==float('inf') or _fv<0:
                    raise ValueError(f"权重 {_k} 必须为有限非负数值")
        for _f in ('max_stocks','time_period','sma_period'):
            _v = getattr(criteria, _f, None)
            if _v is not None and (isinstance(_v,bool) or not isinstance(_v,int)):
                raise ValueError(f"{_f} 须整数")
        # 验证选股数量
        if criteria.max_stocks < 1:
            raise ValueError("选股数量必须大于0")
        if criteria.max_stocks > 500:
            logger.warning(f"选股数量过大（{criteria.max_stocks}），建议不超过500")
        
        # 验证时间周期
        if criteria.time_period < 1:
            raise ValueError("时间周期必须大于0")
        if criteria.time_period > 3650:
            logger.warning(f"时间周期过长（{criteria.time_period}天），建议不超过3650天（10年）")
        
        # 验证市值范围
        if criteria.market_cap_min is not None and criteria.market_cap_max is not None:
            if criteria.market_cap_min > criteria.market_cap_max:
                raise ValueError(f"最小市值（{criteria.market_cap_min}）不能大于最大市值（{criteria.market_cap_max}）")
        
        # 验证市盈率范围
        if criteria.pe_ratio_min is not None and criteria.pe_ratio_max is not None:
            if criteria.pe_ratio_min > criteria.pe_ratio_max:
                raise ValueError(f"最小市盈率（{criteria.pe_ratio_min}）不能大于最大市盈率（{criteria.pe_ratio_max}）")
        
        # 验证市净率范围
        if criteria.pb_ratio_min is not None and criteria.pb_ratio_max is not None:
            if criteria.pb_ratio_min > criteria.pb_ratio_max:
                raise ValueError(f"最小市净率（{criteria.pb_ratio_min}）不能大于最大市净率（{criteria.pb_ratio_max}）")
        
        # 验证ROE范围
        if criteria.roe_min is not None and criteria.roe_max is not None:
            if criteria.roe_min > criteria.roe_max:
                raise ValueError(f"最小ROE（{criteria.roe_min}）不能大于最大ROE（{criteria.roe_max}）")
        
        # 验证技术指标权重
        if criteria.technical_indicators:
            total_weight = sum(criteria.technical_indicators.values())
            if total_weight > 1.0:
                logger.warning(f"技术指标总权重（{total_weight:.1f}）超过1.0，建议控制在1.0以内")
        
        # 验证基本面指标权重
        if criteria.fundamental_indicators:
            total_weight = sum(criteria.fundamental_indicators.values())
            if total_weight > 1.0:
                logger.warning(f"基本面指标总权重（{total_weight:.1f}）超过1.0，建议控制在1.0以内")
        
        logger.debug("选股标准验证通过")
    
    async def _get_strategy_by_id(self, strategy_id: str) -> Optional[Dict[str, Any]]:
        """根据ID或策略类型获取策略"""
        try:
            # 使用DatabaseService的get_ai_strategy方法
            if hasattr(self._database_service, 'get_ai_strategy'):
                strategy = self._database_service.get_ai_strategy(strategy_id)
                return strategy
            else:
                # 如果DatabaseService没有get_ai_strategy方法，使用通用查询方法
                # 判断传入的是策略ID（UUID）还是策略类型
                # 策略ID通常是36字符的UUID，策略类型是简短的字符串
                if len(strategy_id) == 36 and '-' in strategy_id:
                    # 传入的是策略ID，使用id字段查询
                    query = "SELECT * FROM ai_strategies WHERE id = ?"
                else:
                    # 传入的是策略类型，使用strategy_type字段查询
                    query = "SELECT * FROM ai_strategies WHERE strategy_type = ?"
                
                strategy = self._database_service.fetch_one(query, [strategy_id])
                
                # 如果找不到策略，且传入的是策略类型，则创建并保存默认策略
                if not strategy and len(strategy_id) != 36:
                    logger.info(f"未找到策略 {strategy_id}，创建并保存默认策略配置")
                    strategy = self._create_and_save_default_strategy(strategy_id)
                
                return strategy
        except Exception as e:
            logger.error(f"从数据库获取策略失败: {e}")
            return None
    
    def _create_and_save_default_strategy(self, strategy_type: str) -> Dict[str, Any]:
        """创建并保存默认策略配置到数据库
        
        Args:
            strategy_type: 策略类型
            
        Returns:
            策略配置字典
        """
        from datetime import datetime
        
        # 根据策略类型创建默认配置
        default_strategies = {
            "technical": {
                "name": "技术分析策略",
                "description": "基于技术指标的分析策略",
                "strategy_type": strategy_type,
                "parameters": {},
                "weight_config": {},
                "risk_config": {},
                "performance_metrics": {}
            },
            "momentum": {
                "name": "动量策略",
                "description": "基于价格动量的选股策略",
                "strategy_type": strategy_type,
                "parameters": {},
                "weight_config": {},
                "risk_config": {},
                "performance_metrics": {}
            },
            "value": {
                "name": "价值策略",
                "description": "基于价值投资的选股策略",
                "strategy_type": strategy_type,
                "parameters": {},
                "weight_config": {},
                "risk_config": {},
                "performance_metrics": {}
            },
            "growth": {
                "name": "成长策略",
                "description": "基于成长性的选股策略",
                "strategy_type": strategy_type,
                "parameters": {},
                "weight_config": {},
                "risk_config": {},
                "performance_metrics": {}
            },
            "quality": {
                "name": "质量策略",
                "description": "基于公司质量的选股策略",
                "strategy_type": strategy_type,
                "parameters": {},
                "weight_config": {},
                "risk_config": {},
                "performance_metrics": {}
            },
            "dividend": {
                "name": "股息策略",
                "description": "基于股息收益的选股策略",
                "strategy_type": strategy_type,
                "parameters": {},
                "weight_config": {},
                "risk_config": {},
                "performance_metrics": {}
            },
            "quantitative": {
                "name": "量化策略",
                "description": "基于量化模型的选股策略",
                "strategy_type": strategy_type,
                "parameters": {},
                "weight_config": {},
                "risk_config": {},
                "performance_metrics": {}
            },
            "hybrid": {
                "name": "混合策略",
                "description": "综合多种策略的混合选股策略",
                "strategy_type": strategy_type,
                "parameters": {},
                "weight_config": {},
                "risk_config": {},
                "performance_metrics": {}
            }
        }
        
        # 获取默认配置
        if strategy_type in default_strategies:
            strategy_data = default_strategies[strategy_type]
            
            # 保存到数据库
            try:
                strategy_id = self._database_service.create_ai_strategy(strategy_data)
                strategy_data['id'] = strategy_id
                logger.info(f"默认策略已保存到数据库: {strategy_id} ({strategy_type})")
                return strategy_data
            except Exception as e:
                logger.error(f"保存默认策略失败: {e}")
                # 如果保存失败，返回临时配置
                return strategy_data
        else:
            # 未知策略类型
            raise ValueError(f"未知的策略类型: {strategy_type}")
    
    def _create_default_strategy(self, strategy_type: str) -> Dict[str, Any]:
        """创建默认策略配置（仅用于临时配置，不保存到数据库）
        
        注意：此方法已废弃，请使用 _create_and_save_default_strategy
        此方法不会将策略保存到数据库。如果策略不存在，
        系统会记录警告日志，提醒用户通过专门的策略系统框架创建策略。
        
        Args:
            strategy_type: 策略类型
            
        Returns:
            默认策略配置字典（仅用于临时配置）
        """
        # 记录警告：策略不存在，提醒用户通过策略系统框架创建
        logger.warning(
            f"策略类型 '{strategy_type}' 在数据库中不存在。"
            f"请通过专门的策略系统框架创建此策略。"
            f"当前使用临时配置继续选股操作。"
        )
        
        # 生成一个临时的UUID作为strategy_id，以满足外键约束
        import uuid
        temp_strategy_id = str(uuid.uuid4())
        
        # 根据策略类型创建默认配置（仅用于临时配置）
        default_strategies = {
            "technical": {
                "id": temp_strategy_id,
                "name": "技术分析策略",
                "description": "基于技术指标的分析策略",
                "strategy_type": strategy_type,
                "parameters": {},
                "criteria": {
                    "strategy_type": "technical",
                    "risk_level": "moderate",
                    "max_stocks": 50
                }
            },
            "momentum": {
                "id": temp_strategy_id,
                "name": "动量策略",
                "description": "基于价格动量的选股策略",
                "strategy_type": strategy_type,
                "parameters": {},
                "criteria": {
                    "strategy_type": "momentum",
                    "risk_level": "moderate",
                    "max_stocks": 50
                }
            },
            "value": {
                "id": temp_strategy_id,
                "name": "价值策略",
                "description": "基于价值投资的选股策略",
                "strategy_type": strategy_type,
                "parameters": {},
                "criteria": {
                    "strategy_type": "value",
                    "risk_level": "conservative",
                    "max_stocks": 50
                }
            },
            "growth": {
                "id": temp_strategy_id,
                "name": "成长策略",
                "description": "基于成长性的选股策略",
                "strategy_type": strategy_type,
                "parameters": {},
                "criteria": {
                    "strategy_type": "growth",
                    "risk_level": "aggressive",
                    "max_stocks": 50
                }
            },
            "quality": {
                "id": temp_strategy_id,
                "name": "质量策略",
                "description": "基于公司质量的选股策略",
                "strategy_type": strategy_type,
                "parameters": {},
                "criteria": {
                    "strategy_type": "quality",
                    "risk_level": "moderate",
                    "max_stocks": 50
                }
            },
            "dividend": {
                "id": temp_strategy_id,
                "name": "股息策略",
                "description": "基于股息收益的选股策略",
                "strategy_type": strategy_type,
                "parameters": {},
                "criteria": {
                    "strategy_type": "dividend",
                    "risk_level": "conservative",
                    "max_stocks": 50
                }
            },
            "quantitative": {
                "id": temp_strategy_id,
                "name": "量化策略",
                "description": "基于量化模型的选股策略",
                "strategy_type": strategy_type,
                "parameters": {},
                "criteria": {
                    "strategy_type": "quantitative",
                    "risk_level": "moderate",
                    "max_stocks": 50
                }
            },
            "hybrid": {
                "id": strategy_type,
                "name": "混合策略",
                "description": "综合多种策略的选股策略",
                "strategy_type": strategy_type,
                "parameters": {},
                "criteria": {
                    "strategy_type": "hybrid",
                    "risk_level": "moderate",
                    "max_stocks": 50
                }
            }
        }
        
        # 返回默认策略配置，如果策略类型未知，则使用量化策略作为默认
        return default_strategies.get(strategy_type, default_strategies["quantitative"])
    
    async def _save_selection_result(self, result: StockSelectionResult):
        """保存选股结果"""
        try:
            def convert_to_serializable(obj):
                """将不可序列化的对象转换为可序列化的格式"""
                if isinstance(obj, datetime):
                    return obj.isoformat()
                elif isinstance(obj, Enum):
                    return obj.value
                elif isinstance(obj, dict):
                    return {k: convert_to_serializable(v) for k, v in obj.items()}
                elif isinstance(obj, list):
                    return [convert_to_serializable(item) for item in obj]
                else:
                    return obj
            
            # 将 StockSelectionResult 转换为多条单只股票的记录
            results_to_save = []
            
            for stock_code in result.selected_stocks:
                criteria_dict = asdict(result.criteria)
                criteria_dict = convert_to_serializable(criteria_dict)
                
                stock_result = {
                    'id': f"{result.result_id}_{stock_code}",  # 使用 result_id + stock_code 作为唯一ID
                    'strategy_id': result.strategy_id,  # 使用策略ID
                    'selection_date': result.selection_date.isoformat() if result.selection_date else None,
                    'stock_code': stock_code,
                    'stock_name': '',  # 可以从其他数据源获取
                    'industry': '',  # 可以从其他数据源获取
                    'selection_reason': {
                        'overall_explanation': result.overall_explanation,
                        'criteria': criteria_dict,
                        'survivorship_bias_warning': getattr(
                            result, 'survivorship_bias_warning', False),
                        'universe_metadata': getattr(
                            result, 'universe_metadata', {}),
                    },
                    'score': result.stock_scores.get(stock_code),
                    'weight': result.weights.get(stock_code),
                    'confidence': None,  # 未评估不写假0
                    'risk_level': result.criteria.risk_level.value if result.criteria.risk_level else 'moderate',
                    'expected_return': None,  # 未评估不写假0
                    'volatility': None,  # 未评估不写假0
                    'sharpe_ratio': None,  # 未评估不写假0
                    'max_drawdown': None,  # 未评估不写假0
                    'market_cap': None,  # 未评估不写假0
                    'pe_ratio': None,  # 未评估不写假0
                    'pb_ratio': None,  # 未评估不写假0
                    'turnover_rate': None,  # 未评估不写假0
                    'backtested': False
                }
                results_to_save.append(stock_result)
            
            # 保存所有股票的选股结果
            if results_to_save:
                _ok = self._database_service.save_ai_selection_results(results_to_save)
                from core.bool_parsing import receipt_ok as _rok37b
                if not _rok37b(_ok, none_ok=True):
                    raise RuntimeError("选股结果落库回执失败")
                logger.info(f"成功保存选股结果: {result.result_id}, 共 {len(results_to_save)} 只股票")
            else:
                logger.info(f"选股结果为空,未落库: {result.result_id}")
        except Exception as e:
            logger.error(f"保存选股结果失败: {e}")
            raise
    
    def _get_cached_result(self, cache_key: str) -> Optional[StockSelectionResult]:
        """获取缓存结果(副本,外部改动不毒化缓存)"""
        _r=self._cache_service.get(cache_key)
        return __import__('copy').deepcopy(_r) if _r is not None else None
    
    def _cache_result(self, cache_key: str, result: StockSelectionResult):
        """缓存结果(迭代128: 空选股不入正缓存防瞬时空毒化1小时)"""
        if not getattr(result, 'selected_stocks', None):
            return
        self._cache_service.set(cache_key, __import__('copy').deepcopy(result), ttl=timedelta(hours=1))
    
    # 其他策略实现方法
    def _momentum_strategy(
        self,
        stock_data: Dict[str, Dict[str, Any]],
        criteria: StockSelectionCriteria
    ) -> Tuple[List[str], Dict[str, float]]:
        """动量策略实现
        
        基于价格动量和趋势的选股策略
        """
        stock_scores = {}
        
        for stock_code, data in stock_data.items():
            try:
                price_data = data["price_data"]
                if price_data.empty or len(price_data) < 30:
                    continue
                _c=pd.to_numeric(price_data.get('close'),errors='coerce') if 'close' in price_data else None
                _v=pd.to_numeric(price_data.get('volume'),errors='coerce') if 'volume' in price_data else None
                if _c is None or not _c.map(lambda x: x==x and abs(x)!=float('inf') and x>0).all():
                    continue
                if _v is not None and not _v.map(lambda x: x==x and abs(x)!=float('inf') and x>=0).all():
                    continue
                score = 0.0
                
                # 短期动量 (30%)
                momentum_5d = price_data['close'].pct_change(5)
                momentum_10d = price_data['close'].pct_change(10)
                momentum_20d = price_data['close'].pct_change(20)
                
                if not momentum_5d.empty:
                    score += min(momentum_5d.iloc[-1] * 100, 30) * 0.3
                if not momentum_10d.empty:
                    score += min(momentum_10d.iloc[-1] * 100, 30) * 0.15
                if not momentum_20d.empty:
                    score += min(momentum_20d.iloc[-1] * 100, 30) * 0.15
                
                # 趋势强度 (25%)
                sma_20 = price_data['close'].rolling(window=20).mean()
                sma_60 = price_data['close'].rolling(window=60).mean()
                
                if not sma_20.empty and not sma_60.empty:
                    current_price = price_data['close'].iloc[-1]
                    sma_20_current = sma_20.iloc[-1]
                    sma_60_current = sma_60.iloc[-1]
                    
                    # 价格在均线之上
                    if current_price > sma_20_current:
                        score += 10
                    if current_price > sma_60_current:
                        score += 10
                    
                    # 均线多头排列
                    if sma_20_current > sma_60_current:
                        score += 5
                
                # 动量一致性 (20%)
                if not momentum_5d.empty and not momentum_10d.empty:
                    if momentum_5d.iloc[-1] > 0 and momentum_10d.iloc[-1] > 0:
                        score += 10
                    if momentum_5d.iloc[-1] > momentum_10d.iloc[-1]:
                        score += 10
                
                # 成交量动量 (15%)
                if 'volume' in price_data.columns:
                    volume_sma_20 = price_data['volume'].rolling(window=20).mean()
                    if not volume_sma_20.empty:
                        current_volume = price_data['volume'].iloc[-1]
                        volume_ratio = current_volume / volume_sma_20.iloc[-1]
                        score += min(volume_ratio * 5, 15)
                
                # 相对强弱 (10%)
                rsi = self._calculate_rsi(price_data['close'], 14)
                if not rsi.empty:
                    rsi_current = rsi.iloc[-1]
                    # RSI 在 50-70 之间表示强势但不超买
                    if 50 <= rsi_current <= 70:
                        score += 10
                    elif 40 <= rsi_current < 50:
                        score += 5
                
                stock_scores[stock_code] = min(max(score,0.0),100.0) if score==score and abs(score)!=float('inf') else 0.0
                
            except Exception as e:
                logger.warning(f"计算股票 {stock_code} 动量评分失败: {e}")
                continue
        
        # 选择评分最高的股票
        sorted_stocks = sorted(stock_scores.items(), key=lambda x: x[1], reverse=True)
        
        # 根据用户配置的数量选择股票
        top_n = min(criteria.max_stocks, len(sorted_stocks))
        
        selected_stocks = [stock for stock, _sc in sorted_stocks[:top_n] if _sc > 0]
        selected_scores = {stock: stock_scores[stock] for stock in selected_stocks}
        
        return selected_stocks, selected_scores
    
    def _value_strategy(
        self,
        stock_data: Dict[str, Dict[str, Any]],
        criteria: StockSelectionCriteria
    ) -> Tuple[List[str], Dict[str, float]]:
        """价值策略实现
        
        基于估值指标的选股策略
        """
        stock_data = self._require_fundamental_coverage(
            stock_data, [('pe_ratio', 'pe'), ('pb_ratio', 'pb')], '价值')
        
        # 确定权重配置
        if criteria.fundamental_indicators:
            # 使用用户配置的权重
            weights = criteria.fundamental_indicators
            pe_weight = weights.get("PE估值", 0.30)
            pb_weight = weights.get("PB估值", 0.25)
            dividend_weight = weights.get("股息率", 0.20)
            industry_pb_weight = weights.get("市净率相对行业", 0.15)
            fcf_weight = weights.get("自由现金流", 0.10)
        else:
            # 使用默认权重
            pe_weight = 0.30
            pb_weight = 0.25
            dividend_weight = 0.20
            industry_pb_weight = 0.15
            fcf_weight = 0.10
        
        stock_scores = {}
        
        for stock_code, data in stock_data.items():
            try:
                fundamental_data = data.get("fundamental_data", {})
                
                score = 0.0
                
                # PE 估值
                _pe_val = self._fundamental_value(data, 'pe_ratio', 'pe')
                pe_ratio = _pe_val if _pe_val is not None else 0
                pe_score = 0.0
                if pe_ratio > 0:
                    # PE 越低越好，10-20 为合理区间
                    if pe_ratio < 10:
                        pe_score = 100
                    elif pe_ratio < 15:
                        pe_score = 83
                    elif pe_ratio < 20:
                        pe_score = 67
                    elif pe_ratio < 30:
                        pe_score = 33
                    elif pe_ratio < 50:
                        pe_score = 17
                score += pe_score * pe_weight
                
                # PB 估值
                _pb_val = self._fundamental_value(data, 'pb_ratio', 'pb')
                pb_ratio = _pb_val if _pb_val is not None else 0
                pb_score = 0.0
                if pb_ratio > 0:
                    # PB 越低越好，1-3 为合理区间
                    if pb_ratio < 1:
                        pb_score = 100
                    elif pb_ratio < 2:
                        pb_score = 80
                    elif pb_ratio < 3:
                        pb_score = 60
                    elif pb_ratio < 5:
                        pb_score = 40
                    elif pb_ratio < 8:
                        pb_score = 20
                score += pb_score * pb_weight
                
                # 股息率
                dividend_yield = self._finite_or_zero(fundamental_data.get('dividend_yield', 0))
                dividend_score = 0.0
                if dividend_yield > 0:
                    # 股息率越高越好
                    if dividend_yield > 0.05:  # > 5%
                        dividend_score = 100
                    elif dividend_yield > 0.03:  # > 3%
                        dividend_score = 75
                    elif dividend_yield > 0.02:  # > 2%
                        dividend_score = 50
                    elif dividend_yield > 0.01:  # > 1%
                        dividend_score = 25
                score += dividend_score * dividend_weight
                
                # 市净率相对行业
                industry_pb = self._finite_or_zero(fundamental_data.get('industry_pb', 0))
                industry_pb_score = 0.0
                if industry_pb > 0 and pb_ratio > 0:
                    pb_ratio_to_industry = pb_ratio / industry_pb
                    if pb_ratio_to_industry < 0.8:
                        industry_pb_score = 100
                    elif pb_ratio_to_industry < 1.0:
                        industry_pb_score = 67
                    elif pb_ratio_to_industry < 1.2:
                        industry_pb_score = 33
                score += industry_pb_score * industry_pb_weight
                
                # 自由现金流
                fcf_yield = self._finite_or_zero(fundamental_data.get('fcf_yield', 0))
                fcf_score = 0.0
                if fcf_yield > 0:
                    if fcf_yield > 0.05:  # > 5%
                        fcf_score = 100
                    elif fcf_yield > 0.03:  # > 3%
                        fcf_score = 70
                    elif fcf_yield > 0.02:  # > 2%
                        fcf_score = 50
                score += fcf_score * fcf_weight
                
                # 缺失可选字段重归一:只按已评估维度权重,不把没数据当0分
                def _has(_k):
                    _v=fundamental_data.get(_k)
                    return isinstance(_v,(int,float)) and not isinstance(_v,bool) and _v==_v and abs(_v)!=float('inf')
                _cov=(pe_weight if _pe_val is not None else 0)+(pb_weight if _pb_val is not None else 0)\
                    +(dividend_weight if _has('dividend_yield') else 0)\
                    +(industry_pb_weight if (_has('industry_pb') and _pb_val is not None) else 0)\
                    +(fcf_weight if _has('fcf_yield') else 0)
                _tot=pe_weight+pb_weight+dividend_weight+industry_pb_weight+fcf_weight
                self.__dict__.setdefault('last_value_coverage',{})[stock_code]=(_cov/_tot if _tot>0 else 0.0)
                if _cov<=0: continue
                score=score/_cov
                stock_scores[stock_code] = min(max(score,0.0),100.0) if score==score and abs(score)!=float('inf') else 0.0
                
            except Exception as e:
                logger.warning(f"计算股票 {stock_code} 价值评分失败: {e}")
                continue
        
        # 选择评分最高的股票
        sorted_stocks = sorted(stock_scores.items(), key=lambda x: x[1], reverse=True)
        
        # 根据用户配置的数量选择股票
        top_n = min(criteria.max_stocks, len(sorted_stocks))
        
        selected_stocks = [stock for stock, _sc in sorted_stocks[:top_n] if _sc > 0]
        selected_scores = {stock: stock_scores[stock] for stock in selected_stocks}
        
        return selected_stocks, selected_scores
    
    def _growth_strategy(
        self,
        stock_data: Dict[str, Dict[str, Any]],
        criteria: StockSelectionCriteria
    ) -> Tuple[List[str], Dict[str, float]]:
        """成长策略实现
        
        基于成长性指标的选股策略
        """
        
        stock_data = self._require_fundamental_coverage(
            stock_data,
            [('revenue_growth',), ('profit_growth',), ('roe',)], '成长')
        # 确定权重配置
        if criteria.fundamental_indicators:
            # 使用用户配置的权重
            weights = criteria.fundamental_indicators
            revenue_weight = weights.get("营收增长率", 0.30)
            profit_weight = weights.get("净利润增长率", 0.30)
            roe_weight = weights.get("ROE", 0.20)
            momentum_weight = weights.get("价格动量", 0.10)
            industry_growth_weight = weights.get("行业成长性", 0.10)
        else:
            # 使用默认权重
            revenue_weight = 0.30
            profit_weight = 0.30
            roe_weight = 0.20
            momentum_weight = 0.10
            industry_growth_weight = 0.10
        
        stock_scores = {}
        
        for stock_code, data in stock_data.items():
            try:
                fundamental_data = data.get("fundamental_data", {})
                price_data = data.get("price_data")
                
                score = 0.0
                
                # 营收增长率
                revenue_growth = self._finite_or_zero(fundamental_data.get('revenue_growth', 0))
                revenue_score = 0.0
                if revenue_growth > 0:
                    if revenue_growth > 0.30:  # > 30%
                        revenue_score = 100
                    elif revenue_growth > 0.20:  # > 20%
                        revenue_score = 83
                    elif revenue_growth > 0.15:  # > 15%
                        revenue_score = 67
                    elif revenue_growth > 0.10:  # > 10%
                        revenue_score = 50
                    elif revenue_growth > 0.05:  # > 5%
                        revenue_score = 33
                score += revenue_score * revenue_weight
                
                # 净利润增长率
                profit_growth = self._finite_or_zero(fundamental_data.get('profit_growth', 0))
                profit_score = 0.0
                if profit_growth > 0:
                    if profit_growth > 0.30:  # > 30%
                        profit_score = 100
                    elif profit_growth > 0.20:  # > 20%
                        profit_score = 83
                    elif profit_growth > 0.15:  # > 15%
                        profit_score = 67
                    elif profit_growth > 0.10:  # > 10%
                        profit_score = 50
                    elif profit_growth > 0.05:  # > 5%
                        profit_score = 33
                score += profit_score * profit_weight
                
                # ROE
                roe = self._finite_or_zero(fundamental_data.get('roe', 0))
                roe_score = 0.0
                if roe > 0:
                    if roe > 0.20:  # > 20%
                        roe_score = 100
                    elif roe > 0.15:  # > 15%
                        roe_score = 75
                    elif roe > 0.10:  # > 10%
                        roe_score = 50
                    elif roe > 0.05:  # > 5%
                        roe_score = 25
                score += roe_score * roe_weight
                
                # 价格动量
                momentum_score = 0.0
                if price_data is not None and not price_data.empty:
                    momentum_20d = price_data['close'].pct_change(20)
                    if not momentum_20d.empty and momentum_20d.iloc[-1] > 0:
                        momentum_score = min(momentum_20d.iloc[-1] * 100, 100)
                score += momentum_score * momentum_weight
                
                # 行业成长性
                industry_growth = self._finite_or_zero(fundamental_data.get('industry_growth', 0))
                industry_growth_score = 0.0
                if industry_growth > 0:
                    if industry_growth > 0.20:  # > 20%
                        industry_growth_score = 100
                    elif industry_growth > 0.15:  # > 15%
                        industry_growth_score = 70
                    elif industry_growth > 0.10:  # > 10%
                        industry_growth_score = 50
                score += industry_growth_score * industry_growth_weight
                # 缺失可选维度重归一(与价值策略同口径),不把没数据当0分
                def _has(_k):
                    _v=fundamental_data.get(_k)
                    return isinstance(_v,(int,float)) and not isinstance(_v,bool) and _v==_v and abs(_v)!=float('inf')
                _mom_ok = price_data is not None and not getattr(price_data,'empty',True) and 'close' in getattr(price_data,'columns',[])
                _cov=(revenue_weight if _has('revenue_growth') else 0)+(profit_weight if _has('profit_growth') else 0)\
                    +(roe_weight if _has('roe') else 0)+(momentum_weight if _mom_ok else 0)\
                    +(industry_growth_weight if _has('industry_growth') else 0)
                _tot=revenue_weight+profit_weight+roe_weight+momentum_weight+industry_growth_weight
                self.__dict__.setdefault('last_growth_coverage',{})[stock_code]=(_cov/_tot if _tot>0 else 0.0)
                if _cov<=0: continue
                score=score/_cov
                stock_scores[stock_code] = min(max(score,0.0),100.0) if score==score and abs(score)!=float('inf') else 0.0
                
            except Exception as e:
                logger.warning(f"计算股票 {stock_code} 成长评分失败: {e}")
                continue
        
        # 选择评分最高的股票
        sorted_stocks = sorted(stock_scores.items(), key=lambda x: x[1], reverse=True)
        
        # 根据用户配置的数量选择股票
        top_n = min(criteria.max_stocks, len(sorted_stocks))
        
        selected_stocks = [stock for stock, _sc in sorted_stocks[:top_n] if _sc > 0]
        selected_scores = {stock: stock_scores[stock] for stock in selected_stocks}
        
        return selected_stocks, selected_scores
    
    def _quality_strategy(
        self,
        stock_data: Dict[str, Dict[str, Any]],
        criteria: StockSelectionCriteria
    ) -> Tuple[List[str], Dict[str, float]]:
        """质量策略实现
        
        基于财务质量的选股策略
        """
        
        stock_data = self._require_fundamental_coverage(
            stock_data,
            [('roe',), ('debt_ratio', 'asset_liability_ratio')], '质量')
        # 确定权重配置
        if criteria.fundamental_indicators:
            # 使用用户配置的权重
            weights = criteria.fundamental_indicators
            roe_weight = weights.get("ROE", 0.25)
            roa_weight = weights.get("ROA", 0.20)
            debt_ratio_weight = weights.get("资产负债率", 0.20)
            cash_flow_weight = weights.get("现金流", 0.15)
            profit_margin_weight = weights.get("利润质量", 0.10)
            dividend_stability_weight = weights.get("分红稳定性", 0.10)
        else:
            # 使用默认权重
            roe_weight = 0.25
            roa_weight = 0.20
            debt_ratio_weight = 0.20
            cash_flow_weight = 0.15
            profit_margin_weight = 0.10
            dividend_stability_weight = 0.10
        
        stock_scores = {}
        
        for stock_code, data in stock_data.items():
            try:
                fundamental_data = data.get("fundamental_data", {})
                
                score = 0.0
                
                # ROE
                roe = self._finite_or_zero(fundamental_data.get('roe', 0))
                roe_score = 0.0
                if roe > 0:
                    if roe > 0.20:  # > 20%
                        roe_score = 100
                    elif roe > 0.15:  # > 15%
                        roe_score = 80
                    elif roe > 0.10:  # > 10%
                        roe_score = 60
                    elif roe > 0.05:  # > 5%
                        roe_score = 40
                score += roe_score * roe_weight
                
                # ROA
                roa = self._finite_or_zero(fundamental_data.get('roa', 0))
                roa_score = 0.0
                if roa > 0:
                    if roa > 0.10:  # > 10%
                        roa_score = 100
                    elif roa > 0.08:  # > 8%
                        roa_score = 75
                    elif roa > 0.05:  # > 5%
                        roa_score = 50
                    elif roa > 0.03:  # > 3%
                        roa_score = 25
                score += roa_score * roa_weight
                
                # 资产负债率
                _dr = fundamental_data.get('debt_ratio', fundamental_data.get('asset_liability_ratio', 1.0))
                debt_ratio = _dr if (not isinstance(_dr,bool) and isinstance(_dr,(int,float)) and _dr==_dr and abs(_dr)!=float('inf')) else 1.0
                debt_ratio_score = 0.0
                if debt_ratio < 0.3:  # < 30%
                    debt_ratio_score = 100
                elif debt_ratio < 0.5:  # < 50%
                    debt_ratio_score = 75
                elif debt_ratio < 0.7:  # < 70%
                    debt_ratio_score = 50
                elif debt_ratio < 0.8:  # < 80%
                    debt_ratio_score = 25
                score += debt_ratio_score * debt_ratio_weight
                
                # 现金流
                operating_cash_flow = self._finite_or_zero(fundamental_data.get('operating_cash_flow', 0))
                cash_flow_score = 0.0
                if operating_cash_flow > 0:
                    if operating_cash_flow > 1000000000:  # > 10亿
                        cash_flow_score = 100
                    elif operating_cash_flow > 500000000:  # > 5亿
                        cash_flow_score = 67
                    elif operating_cash_flow > 100000000:  # > 1亿
                        cash_flow_score = 33
                score += cash_flow_score * cash_flow_weight
                
                # 利润质量
                net_profit = self._finite_or_zero(fundamental_data.get('net_profit', 0))
                gross_profit = self._finite_or_zero(fundamental_data.get('gross_profit', 0))
                profit_margin_score = 0.0
                if gross_profit > 0:
                    profit_margin = net_profit / gross_profit
                    if profit_margin > 0.30:  # > 30%
                        profit_margin_score = 100
                    elif profit_margin > 0.20:  # > 20%
                        profit_margin_score = 70
                    elif profit_margin > 0.10:  # > 10%
                        profit_margin_score = 50
                score += profit_margin_score * profit_margin_weight
                
                # 分红稳定性
                dividend_growth = self._finite_or_zero(fundamental_data.get('dividend_growth', 0))
                dividend_stability_score = 0.0
                if dividend_growth > 0:
                    if dividend_growth > 0.10:  # > 10%
                        dividend_stability_score = 100
                    elif dividend_growth > 0.05:  # > 5%
                        dividend_stability_score = 70
                    elif dividend_growth > 0.02:  # > 2%
                        dividend_stability_score = 40
                score += dividend_stability_score * dividend_stability_weight
                def _has(_k):
                    _v=fundamental_data.get(_k)
                    return isinstance(_v,(int,float)) and not isinstance(_v,bool) and _v==_v and abs(_v)!=float('inf')
                _cov=(roe_weight if _has('roe') else 0)+(roa_weight if _has('roa') else 0)\
                    +(debt_ratio_weight if (_has('debt_ratio') or _has('asset_liability_ratio')) else 0)\
                    +(cash_flow_weight if _has('operating_cash_flow') else 0)\
                    +(profit_margin_weight if (_has('net_profit') and _has('gross_profit')) else 0)\
                    +(dividend_stability_weight if _has('dividend_growth') else 0)
                _tot=roe_weight+roa_weight+debt_ratio_weight+cash_flow_weight+profit_margin_weight+dividend_stability_weight
                self.__dict__.setdefault('last_quality_coverage',{})[stock_code]=(_cov/_tot if _tot>0 else 0.0)
                if _cov<=0: continue
                score=score/_cov
                stock_scores[stock_code] = min(max(score,0.0),100.0) if score==score and abs(score)!=float('inf') else 0.0
                
            except Exception as e:
                logger.warning(f"计算股票 {stock_code} 质量评分失败: {e}")
                continue
        
        # 选择评分最高的股票
        sorted_stocks = sorted(stock_scores.items(), key=lambda x: x[1], reverse=True)
        
        # 根据用户配置的数量选择股票
        top_n = min(criteria.max_stocks, len(sorted_stocks))
        
        selected_stocks = [stock for stock, _sc in sorted_stocks[:top_n] if _sc > 0]
        selected_scores = {stock: stock_scores[stock] for stock in selected_stocks}
        
        return selected_stocks, selected_scores
    
    def _technical_strategy(self, stock_data: Dict[str, Dict[str, Any]], criteria: StockSelectionCriteria) -> Tuple[List[str], Dict[str, float]]:
        """技术分析策略实现"""
        return self._quantitative_strategy(stock_data, criteria)
    
    def _hybrid_strategy(self, stock_data: Dict[str, Dict[str, Any]], criteria: StockSelectionCriteria) -> Tuple[List[str], Dict[str, float]]:
        """混合策略实现"""
        return self._quantitative_strategy(stock_data, criteria)
    
    def select_stocks(
        self,
        criteria: StockSelectionCriteria,
        strategy: SelectionStrategy,
        error_collector: Optional[ErrorCollector] = None,
        progress_callback: Optional[callable] = None
    ) -> Dict[str, Any]:
        """
        同步选股方法，用于UI调用
        
        Args:
            criteria: 选股标准
            strategy: 选股策略
            error_collector: 错误收集器
            progress_callback: 进度回调函数 callback(progress_percent, status_message)
            
        Returns:
            选股结果字典
        """
        try:
            import asyncio
            
            logger.info(f"开始选股: 策略={strategy.value}, 日期={criteria.selection_date}")
            
            # 根据策略类型获取策略ID
            strategy_id = strategy.value
            if hasattr(self._database_service, 'get_ai_strategy'):
                strategy_data = self._database_service.get_ai_strategy(strategy.value)
                if strategy_data and 'id' in strategy_data:
                    strategy_id = strategy_data['id']
                    logger.info(f"使用策略ID: {strategy_id} (类型: {strategy.value})")
                else:
                    logger.warning(f"未找到策略类型 {strategy.value} 的记录，使用策略类型作为ID")
            
            from utils.async_utils import run_async_blocking
            result = run_async_blocking(
                self.select_stocks_with_explanation(
                    strategy_id=strategy_id,
                    criteria=criteria,
                    error_collector=error_collector,
                    progress_callback=progress_callback
                )
            )
            
            # 获取详细评分数据
            detailed_scores = {}
            if result.portfolio_metrics and isinstance(result.portfolio_metrics, dict):
                detailed_scores = result.portfolio_metrics.get("detailed_scores", {})
            
            _status = result.status.value if result.status else "unknown"
            return {
                "success": _status == "completed",
                "degraded": _status != "completed",
                "data": {
                    "result_id": result.result_id,
                    "strategy_id": result.strategy_id,
                    "selection_date": result.selection_date,
                    "status": result.status.value if result.status else "unknown",
                    "selected_stocks": result.selected_stocks,
                    "stock_scores": result.stock_scores,
                    "detailed_scores": detailed_scores,
                    "weights": result.weights,
                    "explanations": [
                        {
                            "stock_code": exp.stock_code,
                            "selection_reason": exp.selection_reason,
                            "score": exp.score,
                            "key_indicators": exp.key_indicators,
                            "technical_signals": exp.technical_signals,
                            "fundamental_signals": exp.fundamental_signals,
                            "risk_assessment": exp.risk_assessment,
                            "recommendation_strength": exp.recommendation_strength
                        }
                        for exp in result.explanations
                    ],
                    "overall_explanation": result.overall_explanation,
                    "survivorship_bias_warning": getattr(
                        result, 'survivorship_bias_warning', False),
                    "universe_metadata": getattr(
                        result, 'universe_metadata', {}),
                    "portfolio_metrics": result.portfolio_metrics,
                    "computation_time": result.computation_time,
                    "error_summary": error_collector.get_summary() if error_collector else None
                }
            }
        except Exception as e:
            logger.error(f"选股失败: {e}")
            logger.error(traceback.format_exc())
            
            # 记录到错误收集器
            if error_collector:
                error_collector.add_error(
                    error_type=ErrorType.STRATEGY,
                    error_message=f"选股失败: {str(e)}",
                    error_detail=traceback.format_exc(),
                    severity=ErrorSeverity.CRITICAL
                )
            
            return {
                "success": False,
                "error": str(e),
                "error_summary": error_collector.get_summary() if error_collector else None
            }
    
    def shutdown(self):
        """关闭服务"""
        if self._executor:
            self._executor.shutdown(wait=True)
        logger.info("AI选股集成服务已关闭")


# 便捷函数
def get_ai_selection_service() -> Optional[AISelectionIntegrationService]:
    """获取AI选股服务实例"""
    try:
        container = get_service_container()
        if container and container.is_registered(AISelectionIntegrationService):
            return container.resolve(AISelectionIntegrationService)
        return None
    except Exception as e:
        logger.error(f"获取AI选股服务失败: {e}")
        return None