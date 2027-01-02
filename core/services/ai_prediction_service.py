#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
AI预测服务 - 统一的机器学习预测服务

提供：
1. 形态预测
2. 趋势预测  
3. 情绪预测
4. 价格预测
5. 风险预测
"""

import numpy as np
import pandas as pd
from typing import Dict, List, Any, Optional, Tuple, Union
from datetime import datetime, timedelta
import json
import pickle
from utils.safe_pickle import safe_load, safe_loads
import os
import hashlib
from pathlib import Path
import traceback
from enum import Enum
from dataclasses import dataclass
import threading

from loguru import logger
from core.services.tensorflow_gpu_manager import TensorFlowGPUManager
from core.cache_freshness import is_fresh_ts

DL_AVAILABLE = False
TENSORFLOW_AVAILABLE = False

def _check_dl_availability():
    """检查深度学习模块是否可用（延迟检查）"""
    global DL_AVAILABLE, TENSORFLOW_AVAILABLE
    if DL_AVAILABLE:
        logger.debug(f"深度学习模块已检查过，状态: DL_AVAILABLE={DL_AVAILABLE}, TENSORFLOW_AVAILABLE={TENSORFLOW_AVAILABLE}")
        return True
    try:
        logger.info("开始检查深度学习模块可用性...")
        
        # 检查 TensorFlow 是否可用
        try:
            import tensorflow as tf
            logger.info("TensorFlow 导入成功")
        except ImportError as e:
            logger.warning(f"TensorFlow 未安装: {e}")
            logger.warning("深度学习功能将不可用，将使用统计模型")
            DL_AVAILABLE = False
            TENSORFLOW_AVAILABLE = False
            return False
        
        # 确保项目根目录在 Python 路径中
        import sys
        import os
        from pathlib import Path
        
        # 统一使用 __file__ 方式查找项目根目录（最稳定）
        # 不再使用多种方式查找，避免不确定性
        try:
            project_root = Path(__file__).resolve().parent.parent.parent
            # 验证路径是否有效
            if not project_root.exists():
                raise ValueError(f"项目根目录不存在: {project_root}")
        except Exception as e:
            logger.warning(f"无法确定项目根目录: {e}")
            DL_AVAILABLE = False
            TENSORFLOW_AVAILABLE = False
            return False
        
        # 规范化路径（解决大小写和符号链接问题）
        project_root = project_root.resolve()
        project_root_str = str(project_root)
        
        # 检查路径是否已在 sys.path 中（忽略大小写，Windows兼容）
        path_in_sys = any(
            Path(p).resolve() == project_root 
            for p in sys.path 
            if p and Path(p).exists()
        )
        
        if not path_in_sys:
            sys.path.insert(0, project_root_str)
            logger.info(f"已将项目根目录添加到 sys.path: {project_root_str}")
        
        # 安全地清理 models 模块缓存：只清理当前进程加载的旧版本
        # 使用列表副本避免在迭代时修改字典
        models_to_remove = [k for k in list(sys.modules.keys()) if k == 'models' or k.startswith('models.')]
        if models_to_remove:
            logger.debug(f"清理 {len(models_to_remove)} 个旧的 models 模块缓存")
            for k in models_to_remove:
                try:
                    del sys.modules[k]
                except KeyError:
                    pass  # 模块已被其他代码删除，忽略
        
        # 使用 importlib 直接导入模块
        import importlib.util
        
        # 尝试导入深度学习模块
        try:
            dl_path = project_root / 'models' / 'deep_learning.py'
            spec = importlib.util.spec_from_file_location('models.deep_learning', dl_path)
            if spec is None or spec.loader is None:
                raise ImportError(f"无法加载模块: {dl_path}")
            dl_module = importlib.util.module_from_spec(spec)
            sys.modules['models.deep_learning'] = dl_module
            
            # 先创建 models 包
            if 'models' not in sys.modules:
                models_init = project_root / 'models' / '__init__.py'
                models_spec = importlib.util.spec_from_file_location('models', models_init)
                if models_spec and models_spec.loader:
                    models_module = importlib.util.module_from_spec(models_spec)
                    sys.modules['models'] = models_module
                    models_spec.loader.exec_module(models_module)
            
            spec.loader.exec_module(dl_module)
            logger.info("models.deep_learning 导入成功")
        except Exception as e:
            logger.warning(f"models.deep_learning 导入失败: {e}")
            logger.warning("深度学习模块不可用，将使用统计模型")
            DL_AVAILABLE = False
            TENSORFLOW_AVAILABLE = False
            return False
        
        # 尝试导入模型评估模块
        try:
            me_path = project_root / 'models' / 'model_evaluation.py'
            me_spec = importlib.util.spec_from_file_location('models.model_evaluation', me_path)
            if me_spec is None or me_spec.loader is None:
                raise ImportError(f"无法加载模块: {me_path}")
            me_module = importlib.util.module_from_spec(me_spec)
            sys.modules['models.model_evaluation'] = me_module
            me_spec.loader.exec_module(me_module)
            logger.info("models.model_evaluation 导入成功")
        except Exception as e:
            logger.warning(f"models.model_evaluation 导入失败: {e}")
            logger.warning("模型评估模块不可用，将使用统计模型")
            DL_AVAILABLE = False
            TENSORFLOW_AVAILABLE = False
            return False
        
        # 所有模块导入成功
        DL_AVAILABLE = True
        TENSORFLOW_AVAILABLE = dl_module.TENSORFLOW_AVAILABLE
        logger.info(f"深度学习模块检查成功: DL_AVAILABLE={DL_AVAILABLE}, TENSORFLOW_AVAILABLE={TENSORFLOW_AVAILABLE}")
        return True
        
    except Exception as e:
        logger.error(f"❌ 深度学习模块检查时发生异常: {e}")
        import traceback
        logger.error(traceback.format_exc())
        DL_AVAILABLE = False
        TENSORFLOW_AVAILABLE = False
        logger.warning("深度学习模块不可用，将使用统计模型")
        return False

GPU_MANAGER_AVAILABLE = False

from core.services.base_service import BaseService

IncrementalTrainingModel = None

def _check_model_training_available():
    """检查增量训练模型是否可用"""
    global IncrementalTrainingModel
    if IncrementalTrainingModel is not None:
        return True
    try:
        from core.services.model_training_service import IncrementalTrainingModel
        return True
    except ImportError:
        return False

# 添加模型类型映射字典
MODEL_TYPE_DISPLAY_NAMES = {
    'deep_learning': '深度学习',
    'statistical': '统计模型',
    'rule_based': '规则模型',
    'ensemble': '集成模型',
    'rule_ensemble': '规则集成(无真模型)',
    'pattern_analysis': '形态分析',
    'pattern_analysis_fallback': '形态分析（后备）',
    'fallback': '后备模型',
    'transformer': 'Transformer模型',
    'lstm': 'LSTM模型',
    'cnn': 'CNN模型',
    'gan': '生成对抗网络',
    'reinforcement': '强化学习',
    'bayesian': '贝叶斯模型',
    'gradient_boosting': '梯度提升',
    'svm': '支持向量机',
    'random_forest': '随机森林',
    'neural_network': '神经网络',
    'garch_ewma': 'GARCH-EWMA模型',
    'dcc_garch': 'DCC-GARCH模型',
    'statistical_anomaly': '统计异常检测',
    'volatility_quantile_regime': '波动率分位数状态模型',
    'amihud_liquidity': 'Amihud流动性模型',
    'technical_momentum': '技术动量模型',
    'technical_reversal': '技术反转模型',
    'technical_sr': '技术支撑阻力模型',
    'volume_profile': '成交量分布模型',
    'seasonal_analysis': '季节性分析模型'
}


def get_model_display_name(model_type: str) -> str:
    """获取模型类型的中文显示名称"""
    return MODEL_TYPE_DISPLAY_NAMES.get(model_type, model_type)


def get_supported_prediction_types() -> List[str]:
    """获取支持的预测类型列表"""
    return [
        PredictionType.PATTERN, PredictionType.TREND, PredictionType.SENTIMENT,
        PredictionType.PRICE, PredictionType.RISK, PredictionType.EXECUTION_TIME,
        PredictionType.PARAMETER_OPTIMIZATION, PredictionType.VOLATILITY,
        PredictionType.CORRELATION, PredictionType.ANOMALY, PredictionType.MARKET_REGIME,
        PredictionType.LIQUIDITY, PredictionType.MOMENTUM, PredictionType.REVERSAL,
        PredictionType.SUPPORT_RESISTANCE, PredictionType.VOLUME_PROFILE, PredictionType.SEASONALITY
    ]


def get_prediction_type_description(prediction_type: str) -> str:
    """获取预测类型的描述"""
    descriptions = {
        PredictionType.PATTERN: "技术形态识别和信号预测",
        PredictionType.TREND: "价格趋势方向和强度预测",
        PredictionType.SENTIMENT: "市场情绪和投资者心理预测",
        PredictionType.PRICE: "未来价格水平和目标位预测",
        PredictionType.RISK: "投资风险评估和风险等级预测",
        PredictionType.EXECUTION_TIME: "任务执行时间预测和优化",
        PredictionType.PARAMETER_OPTIMIZATION: "系统参数优化建议",
        PredictionType.VOLATILITY: "价格波动率预测和波动性分析",
        PredictionType.CORRELATION: "资产间相关性预测和关联分析",
        PredictionType.ANOMALY: "异常行为检测和风险预警",
        PredictionType.MARKET_REGIME: "市场状态识别和转换预测",
        PredictionType.LIQUIDITY: "市场流动性评估和预测",
        PredictionType.MOMENTUM: "价格动量分析和趋势强度预测",
        PredictionType.REVERSAL: "趋势反转信号识别和预测",
        PredictionType.SUPPORT_RESISTANCE: "关键支撑阻力位预测",
        PredictionType.VOLUME_PROFILE: "成交量分布分析和价值区域预测",
        PredictionType.SEASONALITY: "季节性效应分析和时间周期预测"
    }
    return descriptions.get(prediction_type, "未知预测类型")


class AIModelType:
    """AI模型类型"""
    DEEP_LEARNING = "deep_learning"
    ENSEMBLE = "ensemble"
    STATISTICAL = "statistical"
    RULE_BASED = "rule_based"

    # 新增模型类型
    TRANSFORMER = "transformer"  # Transformer模型
    LSTM = "lstm"              # LSTM模型
    CNN = "cnn"                # CNN模型
    GAN = "gan"                # 生成对抗网络
    REINFORCEMENT = "reinforcement"  # 强化学习
    BAYESIAN = "bayesian"      # 贝叶斯模型
    GRADIENT_BOOSTING = "gradient_boosting"  # 梯度提升
    SVM = "svm"                # 支持向量机
    RANDOM_FOREST = "random_forest"  # 随机森林
    NEURAL_NETWORK = "neural_network"  # 神经网络


class PredictionType:
    """预测类型"""
    PATTERN = "pattern"      # 形态预测
    TREND = "trend"         # 趋势预测
    SENTIMENT = "sentiment"  # 情绪预测
    PRICE = "price"         # 价格预测
    RISK = "risk"           # 风险预测
    RISK_FORECAST = "risk_forecast"  # 风险趋势预测
    EXECUTION_TIME = "execution_time"  # 执行时间预测
    PARAMETER_OPTIMIZATION = "parameter_optimization"  # 参数优化预测

    # 新增预测类型
    VOLATILITY = "volatility"  # 波动率预测
    CORRELATION = "correlation"  # 相关性预测
    ANOMALY = "anomaly"      # 异常检测
    MARKET_REGIME = "market_regime"  # 市场状态预测
    LIQUIDITY = "liquidity"  # 流动性预测
    MOMENTUM = "momentum"    # 动量预测
    REVERSAL = "reversal"    # 反转预测
    SUPPORT_RESISTANCE = "support_resistance"  # 支撑阻力预测
    VOLUME_PROFILE = "volume_profile"  # 成交量分布预测
    SEASONALITY = "seasonality"  # 季节性预测


class AIPredictionService(BaseService):
    """AI预测服务（单例模式）"""
    
    _instance = None
    _initialized = False
    _lock = threading.Lock()
    
    def __new__(cls):
        """单例模式：确保只有一个实例"""
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(self):
        """初始化AI预测服务"""
        if AIPredictionService._initialized:
            return
        with AIPredictionService._lock:
            if AIPredictionService._initialized:
                return
            AIPredictionService._initialized = True
        
        super().__init__()

        # 从数据库加载配置
        self._load_config_from_database()

        # 模型缓存
        self._models = {}
        self._model_metadata: Dict[str, Dict[str, Any]] = {}
        self._predictions_cache = {}
        self._cache_timestamps: Dict[str, float] = {}  # 缓存时间戳
        self._last_update = {}

        # 添加：缓存统计（用于计算真实的缓存命中率）
        self._cache_hits = 0
        self._cache_misses = 0

        # 警告频率限制
        self._last_warning_time = {}  # 记录每种预测类型的最后警告时间
        self._warning_interval = 60  # 警告间隔（秒）

        # 缓存ML库导入状态
        self._ml_libs_cache = None

        # GPU管理器初始化
        self._gpu_manager = None
        self._gpu_enabled = False
        self._gpu_configured = False
        self._initialize_gpu_manager()

        # 初始化模型
        self._initialize_models()

    def _initialize_gpu_manager(self):
        """初始化GPU管理器"""

        try:
            logger.info("=== 初始化TensorFlow GPU管理器 ===")
            
            # 创建GPU管理器实例
            self._gpu_manager = TensorFlowGPUManager()
            
            # 自动配置GPU
            gpu_success = self._gpu_manager.auto_detect_and_configure()
            self._gpu_configured = gpu_success
            
            if gpu_success:
                self._gpu_enabled = True
                device = self._gpu_manager.get_device_strategy()
                logger.info(f"GPU配置成功，设备策略: {device}")
            else:
                self._gpu_enabled = False
                logger.warning("⚠️ GPU配置失败，回退到CPU模式")
            
            # 记录GPU状态信息
            status_info = self._gpu_manager.get_status_info()
            logger.info(f"GPU状态详情: {status_info}")
            
        except Exception as e:
            logger.error(f"❌ GPU管理器初始化失败: {e}")
            self._gpu_enabled = False
            self._gpu_configured = False
            self._gpu_manager = None

    def get_gpu_status(self) -> Dict[str, Any]:
        """获取GPU状态信息"""
        if not self._gpu_manager:
            return {
                'enabled': False,
                'configured': False,
                'device_strategy': '/CPU:0',
                'gpu_info': {},
                'tensorflow_info': {}
            }
        
        return {
            'enabled': self._gpu_enabled,
            'configured': self._gpu_configured,
            'device_strategy': self._gpu_manager.get_device_strategy(),
            'gpu_info': self._gpu_manager.get_status_info().get('gpu_info', {}),
            'tensorflow_info': self._gpu_manager.get_status_info().get('tensorflow_info', {})
        }

    def get_device_for_prediction(self) -> str:
        """获取预测用设备"""
        if self._gpu_manager:
            return self._gpu_manager.get_device_strategy()
        else:
            return '/CPU:0'

    def _should_warn(self, prediction_type: str) -> bool:
        """检查是否应该输出警告（避免重复警告）"""
        import time
        current_time = time.time()
        last_time = self._last_warning_time.get(prediction_type, 0)

        if current_time - last_time > self._warning_interval:
            self._last_warning_time[prediction_type] = current_time
            return True
        return False

    def _import_ml_libraries(self) -> Optional[Dict[str, Any]]:
        """统一的机器学习库导入方法"""
        if self._ml_libs_cache is not None:
            if self._ml_libs_cache.get('available'):
                return dict(self._ml_libs_cache)  # 浅拷贝隔离键增删,模块对象不可深拷贝
            import time as _time
            if is_fresh_ts(self._ml_libs_cache.get('failed_at', 0), 300):  # 未来failed_at不得永生负缓存
                return None  # 负缓存返None,不得以真值dict穿过守卫
            self._ml_libs_cache = None  # TTL到期允许装库后恢复

        try:
            from scipy.optimize import minimize
            from sklearn.ensemble import RandomForestRegressor
            from sklearn.model_selection import cross_val_score
            from sklearn.preprocessing import StandardScaler
            import joblib

            self._ml_libs_cache = {
                'minimize': minimize,
                'RandomForestRegressor': RandomForestRegressor,
                'cross_val_score': cross_val_score,
                'StandardScaler': StandardScaler,
                'joblib': joblib,
                'available': True
            }
            return dict(self._ml_libs_cache)
        except ImportError as e:
            logger.warning(f"机器学习库导入失败: {e}")
            import time as _time
            self._ml_libs_cache = {'available': False, 'failed_at': _time.time()}
            return None

    def predict(self, prediction_type: str, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """
        统一预测接口

        Args:
            prediction_type: 预测类型 (PredictionType中的值)
            data: 预测数据

        Returns:
            预测结果字典
        """
        if getattr(self,'_disposed',False): return None
        try:
            if prediction_type == PredictionType.EXECUTION_TIME:
                return self.predict_execution_time(data)
            elif prediction_type == PredictionType.PARAMETER_OPTIMIZATION:
                return self.predict_parameter_optimization(data)
            elif prediction_type == PredictionType.PATTERN:
                # 需要DataFrame格式的K线数据
                if 'kdata' in data:
                    return self.predict_patterns(data['kdata'], data.get('patterns', []))
            elif prediction_type == PredictionType.TREND:
                if 'kdata' in data:
                    return self.predict_trend(data['kdata'], data.get('timeframe', 5))
            elif prediction_type == PredictionType.SENTIMENT:
                if 'kdata' in data:
                    return self.predict_sentiment(data['kdata'], data.get('market_data'))
            elif prediction_type == PredictionType.PRICE:
                if 'kdata' in data:
                    return self.predict_price(data['kdata'], data.get('horizon', 5))
            elif prediction_type == PredictionType.VOLATILITY:
                if 'kdata' in data:
                    return self.predict_volatility(data['kdata'], data.get('horizon', 5))
            elif prediction_type == PredictionType.CORRELATION:
                if 'kdata1' in data and 'kdata2' in data:
                    return self.predict_correlation(data['kdata1'], data['kdata2'], data.get('window', 20))
            elif prediction_type == PredictionType.ANOMALY:
                if 'kdata' in data:
                    return self.detect_anomalies(data['kdata'], data.get('threshold', 2.0))
            elif prediction_type == PredictionType.MARKET_REGIME:
                if 'kdata' in data:
                    return self.predict_market_regime(data['kdata'])
            elif prediction_type == PredictionType.LIQUIDITY:
                if 'kdata' in data:
                    return self.predict_liquidity(data['kdata'])
            elif prediction_type == PredictionType.MOMENTUM:
                if 'kdata' in data:
                    return self.predict_momentum(data['kdata'], data.get('period', 14))
            elif prediction_type == PredictionType.REVERSAL:
                if 'kdata' in data:
                    return self.predict_reversal(data['kdata'])
            elif prediction_type == PredictionType.SUPPORT_RESISTANCE:
                if 'kdata' in data:
                    return self.predict_support_resistance(data['kdata'])
            elif prediction_type == PredictionType.VOLUME_PROFILE:
                if 'kdata' in data:
                    return self.predict_volume_profile(data['kdata'])
            elif prediction_type == PredictionType.SEASONALITY:
                if 'kdata' in data:
                    return self.predict_seasonality(data['kdata'])
            elif prediction_type == PredictionType.RISK_FORECAST:
                if 'kdata' in data:
                    return self.predict_risk_forecast(data['kdata'])
            else:
                if self._should_warn(prediction_type):
                    logger.warning(f"不支持的预测类型: {prediction_type}")
                return None

        except Exception as e:
            logger.error(f"预测失败 ({prediction_type}): {e}")
            return None

    def predict_parameter_optimization(self, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """
        预测最优参数配置

        Args:
            data: 包含current_config和historical_data的字典

        Returns:
            优化参数建议
        """
        try:
            current_config = data.get('current_config', {})
            historical_data = data.get('historical_data', [])

            if not historical_data:
                logger.warning("缺少历史数据，无法进行参数优化")
                return None

            # 尝试使用机器学习优化
            try:
                return self._ml_parameter_optimization(current_config, historical_data)
            except Exception as e:
                logger.warning(f"ML参数优化失败，使用统计方法: {e}")
                return self._statistical_parameter_optimization(current_config, historical_data)

        except Exception as e:
            logger.error(f"参数优化预测失败: {e}")
            return None

    def _ml_parameter_optimization(self, current_config: Dict[str, Any], historical_data: List[Dict]) -> Optional[Dict[str, Any]]:
        """使用机器学习进行参数优化"""
        try:
            # 使用统一的ML库导入
            ml_libs = self._import_ml_libraries()
            if not ml_libs:
                raise ImportError("scikit-learn或scipy不可用")

            if len(historical_data) < 5:
                raise ValueError("历史数据不足，无法训练ML模型")

            # 准备训练数据
            X, y_time, y_success = self._prepare_optimization_data(historical_data)

            if len(X) < 3:
                raise ValueError("有效训练数据不足")

            # 训练执行时间预测模型
            RandomForestRegressor = ml_libs['RandomForestRegressor']
            time_model = RandomForestRegressor(n_estimators=50, random_state=42)
            time_model.fit(X, y_time)

            # 训练成功率预测模型
            success_model = RandomForestRegressor(n_estimators=50, random_state=42)
            success_model.fit(X, y_success)

            # 定义优化目标函数
            def objective_function(params):
                batch_size, max_workers = params
                batch_size = int(max(500, min(5000, batch_size)))
                max_workers = int(max(2, min(8, max_workers)))

                # 预测执行时间和成功率
                features = self._extract_optimization_features(
                    current_config, batch_size, max_workers
                )

                pred_time = time_model.predict([features])[0]
                pred_success = success_model.predict([features])[0]

                # 综合目标：最小化执行时间，最大化成功率
                # 权重：执行时间70%，成功率30%
                score = 0.7 * pred_time + 0.3 * (1 - pred_success) * 1000
                return score

            # 参数边界
            bounds = [(500, 5000), (2, 8)]  # batch_size, max_workers

            # 初始猜测
            x0 = [current_config.get('batch_size', 1000), current_config.get('max_workers', 4)]

            # 执行优化
            minimize = ml_libs['minimize']
            result = minimize(objective_function, x0, bounds=bounds, method='L-BFGS-B')

            if result.success and all(isinstance(v,(int,float)) and v==v and abs(v)!=float('inf') for v in result.x):
                optimal_batch_size = int(max(500, min(5000, result.x[0])))
                optimal_workers = int(max(2, min(8, result.x[1])))

                # 计算预期改进
                current_features = self._extract_optimization_features(
                    current_config,
                    current_config.get('batch_size', 1000),
                    current_config.get('max_workers', 4)
                )
                optimal_features = self._extract_optimization_features(
                    current_config, optimal_batch_size, optimal_workers
                )

                current_time = time_model.predict([current_features])[0]
                optimal_time = time_model.predict([optimal_features])[0]

                current_success = success_model.predict([current_features])[0]
                optimal_success = success_model.predict([optimal_features])[0]

                # 计算置信度（基于交叉验证分数）
                cross_val_score = ml_libs['cross_val_score']
                time_cv_scores = cross_val_score(time_model, X, y_time, cv=min(3, len(X)))
                success_cv_scores = cross_val_score(success_model, X, y_success, cv=min(3, len(X)))
                confidence = (np.mean(time_cv_scores) + np.mean(success_cv_scores)) / 2

                return {
                    'success': True,
                    'optimized_parameters': {
                        'batch_size': optimal_batch_size,
                        'max_workers': optimal_workers
                    },
                    'confidence': None, 'score': (float(max(0.0, min(1.0, confidence))) if confidence==confidence and abs(confidence)!=float('inf') else None), 'confidence_calibrated': False,  # CV均分未校准;NaN不clamp满分
                    'reasoning': f"基于{len(historical_data)}条历史记录的ML优化",
                    'method': 'machine_learning',
                    'expected_improvement': {
                        'execution_time_reduction': (max(0,(current_time-optimal_time)/current_time) if current_time and current_time==current_time and optimal_time==optimal_time else None),
                        'success_rate_improvement': (max(0,optimal_success-current_success) if optimal_success==optimal_success and current_success==current_success else None)
                    },
                    'model_performance': {
                        'time_model_score': np.mean(time_cv_scores),
                        'success_model_score': np.mean(success_cv_scores)
                    }
                }
            else:
                raise ValueError("优化算法未收敛")

        except Exception as e:
            logger.error(f"ML参数优化失败: {e}")
            raise  # 上抛让统计回退接管,不得吞成None使回退恒死

    def _statistical_parameter_optimization(self, current_config: Dict[str, Any], historical_data: List[Dict]) -> Optional[Dict[str, Any]]:
        """使用统计方法进行参数优化"""
        # 分析历史执行数据
        execution_times = []
        success_rates = []
        batch_sizes = []
        worker_counts = []

        for record in historical_data:
            if record.get('execution_time'):
                execution_times.append(record['execution_time'])
                success_rates.append(1.0 if record.get('status') == 'completed' else 0.0)
                batch_sizes.append(record.get('batch_size', 1000))
                worker_counts.append(record.get('max_workers', 4))

        if not execution_times:
            return None

        # 计算相关性和最优值
        import pandas as pd
        df = pd.DataFrame({
            'execution_time': execution_times,
            'success_rate': success_rates,
            'batch_size': batch_sizes,
            'max_workers': worker_counts
        })

        # 找到执行时间最短且成功率高的配置
        df['score'] = df['success_rate'] - (df['execution_time'] / df['execution_time'].max()) * 0.5
        best_idx = df['score'].idxmax()

        optimal_batch_size = int(df.loc[best_idx, 'batch_size'])
        optimal_workers = int(df.loc[best_idx, 'max_workers'])

        # 计算置信度
        _cv = df['score'].std() / df['score'].mean() if df['score'].mean() > 0 else None
        confidence = float(max(0.0, min(1.0, 1 - _cv))) if (_cv is not None and _cv==_cv and abs(_cv)!=float('inf')) else None  # NaN不clamp满分

        return {
            'success': True,
            'optimized_parameters': {
                'batch_size': optimal_batch_size,
                'max_workers': optimal_workers
            },
            'confidence': None, 'score': confidence, 'confidence_calibrated': False,
            'reasoning': f"基于{len(historical_data)}条历史记录的统计分析",
            'method': 'statistical',
            'expected_improvement': {
                'execution_time_reduction': max(0, (np.mean(execution_times) - df.loc[best_idx, 'execution_time']) / np.mean(execution_times)),
                'success_rate_improvement': max(0, df.loc[best_idx, 'success_rate'] - np.mean(success_rates))
            }
        }

    def _prepare_optimization_data(self, historical_data: List[Dict]) -> Tuple[List[List[float]], List[float], List[float]]:
        """准备优化训练数据"""
        X = []
        y_time = []
        y_success = []

        for record in historical_data:
            if record.get('execution_time') and record.get('batch_size') and record.get('max_workers'):
                features = self._extract_optimization_features(
                    record,
                    record['batch_size'],
                    record['max_workers']
                )
                X.append(features)
                y_time.append(record['execution_time'])
                y_success.append(1.0 if record.get('status') == 'completed' else 0.0)

        return X, y_time, y_success

    def _extract_optimization_features(self, config: Dict[str, Any], batch_size: int, max_workers: int) -> List[float]:
        """提取优化特征"""
        features = []

        # 基础配置特征
        features.append(np.log10(max(1, len(config.get('symbols', [])))))  # 股票数量
        features.append(np.log10(max(1, batch_size)))  # 批次大小
        features.append(max_workers)  # 工作线程数

        # 数据源特征编码
        data_source = config.get('data_source', 'unknown')
        source_encoding = {
            'tongdaxin': 1, 'eastmoney': 2, 'sina': 3, 'unknown': 0
        }
        features.append(source_encoding.get(data_source, 0))

        # 频率特征编码
        frequency = config.get('frequency', 'daily')
        if isinstance(frequency, str):
            freq_encoding = {
                'tick': 1, '1min': 2, '5min': 3, '15min': 4,
                '30min': 5, '1h': 6, 'daily': 7, 'weekly': 8
            }
            features.append(freq_encoding.get(frequency, 7))
        else:
            features.append(7)  # 默认daily

        # 计算资源利用率特征
        features.append(batch_size / max_workers)  # 每线程处理量

        return features

    def _load_config_from_database(self):
        """从数据库加载配置"""
        try:
            from db.models.ai_config_models import get_ai_config_manager
            config_manager = get_ai_config_manager()

            # 加载各种配置
            self.model_config = config_manager.get_config('model_config') or {
                'enabled': True,
                'model_type': AIModelType.ENSEMBLE,
                'confidence_threshold': 0.7,
                'prediction_horizon': 5,
                'feature_window': 20,
                'cache_size': 1000,
                'model_update_interval': 24
            }

            self.validation_config = config_manager.get_config('validation') or {
                'min_data_points': 10,
                'max_prediction_horizon': 30,
                'max_data_rows': 10000,
                'required_columns': ['open', 'high', 'low', 'close']
            }

            self.feature_config = config_manager.get_config('feature_config') or {
                'technical_indicators': True,
                'pattern_features': True,
                'volume_features': True,
                'price_features': True,
                'volatility_features': True
            }

            self.cache_config = config_manager.get_config('cache_config') or {
                'enable_cache': True,
                'cache_ttl': 300,
                'max_cache_size': 1000
            }

            # 新增配置
            self.algorithm_config = config_manager.get_config('algorithm_config') or {
                'enable_advanced_algorithms': True,
                'use_ensemble_methods': True,
                'enable_real_time_learning': False,
                'model_update_frequency': 'daily',
                'performance_threshold': 0.7
            }

            self.prediction_config = config_manager.get_config('prediction_config') or {
                'default_confidence_threshold': 0.6,
                'max_prediction_horizon': 30,
                'enable_uncertainty_quantification': True,
                'use_bayesian_inference': False
            }

            self.logging_config = config_manager.get_config('logging') or {
                'log_predictions': True,
                'log_level': 'INFO',
                'detailed_errors': True
            }

            self.last_load_error = None
            logger.info("AI预测配置已从数据库加载")
            return True

        except Exception as e:
            # 加载失败不得默认启用复活已保存禁用
            self.last_load_error = str(e)
            logger.warning(f"从数据库加载配置失败，保持禁用: {e}")
            self.model_config = {
                'enabled': False,
                'model_type': AIModelType.ENSEMBLE,
                'confidence_threshold': 0.7,
                'prediction_horizon': 5,
                'feature_window': 20,
                'cache_size': 1000,
                'model_update_interval': 24
            }

            self.validation_config = {
                'min_data_points': 10,
                'max_prediction_horizon': 30,
                'max_data_rows': 10000,
                'required_columns': ['open', 'high', 'low', 'close']
            }

            self.feature_config = {
                'technical_indicators': True,
                'pattern_features': True,
                'volume_features': True,
                'price_features': True,
                'volatility_features': True
            }

            self.cache_config = {
                'enable_cache': False,
                'cache_ttl': 300,
                'max_cache_size': 1000
            }

            # 新增默认配置
            self.algorithm_config = {
                'enable_advanced_algorithms': True,
                'use_ensemble_methods': True,
                'enable_real_time_learning': False,
                'model_update_frequency': 'daily',
                'performance_threshold': 0.7
            }

            self.prediction_config = {
                'default_confidence_threshold': 0.6,
                'max_prediction_horizon': 30,
                'enable_uncertainty_quantification': True,
                'use_bayesian_inference': False
            }

            self.logging_config = {
                'log_predictions': True,
                'log_level': 'INFO',
                'detailed_errors': True
            }
            return False

    @staticmethod
    def _kdata_attrs_degraded(kdata) -> Dict[str, Any]:
        """attrs 降级标记提取:degraded/stale/partial/error/complete=False。"""
        _attrs = getattr(kdata, 'attrs', {}) or {}
        from core.bool_parsing import strict_bool as _sb
        _reasons = []
        for _k in ('degraded', 'stale', 'partial'):
            _v = _attrs.get(_k)
            if _v is None:
                continue
            # 字符串原因(如'degraded=partial_data')也算降级,'false'/'0'不算
            if _sb(_v) or (isinstance(_v, str) and _v.strip().lower()
                           not in ('', 'false', '0', 'none')):
                _reasons.append(_k)
        if _attrs.get('error'):
            _reasons.append('error')
        if 'complete' in _attrs and _attrs.get('complete') is not None \
                and not _sb(_attrs.get('complete')):
            _reasons.append('incomplete')
        return {'reasons': _reasons, 'as_of': _attrs.get('as_of'),
                'stale': 'stale' in _reasons, 'partial': 'partial' in _reasons}

    def _stamp_attrs_degraded(self, result, kdata):
        """预测结果透传数据降级:陈旧/半成品数据不冒充新鲜满分特征。"""
        if not isinstance(result, dict):
            return result
        _info = self._kdata_attrs_degraded(kdata)
        if _info['reasons']:
            result = dict(result)
            result['degraded'] = True
            _prev = list(result.get('degraded_reasons') or [])
            result['degraded_reasons'] = _prev + [
                f"data_{_r}" for _r in _info['reasons']
                if f"data_{_r}" not in _prev]
            result['data_stale'] = _info['stale']
            result['data_partial'] = _info['partial']
            if _info['as_of'] is not None:
                result['data_as_of'] = _info['as_of']
        return result

    def _validate_kdata(self, kdata: pd.DataFrame) -> bool:
        """
        验证K线数据格式和内容

        Args:
            kdata: K线数据DataFrame

        Returns:
            验证是否通过

        Raises:
            ValueError: 数据格式错误
            TypeError: 数据类型错误
        """
        required_columns = ['open', 'high', 'low', 'close']

        # 检查基础格式
        if kdata is None or kdata.empty:
            logger.warning("K线数据为空")
            return False
        if len(kdata) < 20:
            logger.warning(f"K线样本不足({len(kdata)}<20),不以中性特征编造方向分")
            return False

        # 检查必需列
        missing_columns = [col for col in required_columns if col not in kdata.columns]
        if missing_columns:
            raise ValueError(f"K线数据缺少必需列: {missing_columns}")

        if kdata.columns.duplicated().any():
            raise ValueError("K线数据列名重复拒绝")
        # 检查数据类型(bool 是 numeric 子类须先拒,True不得冒充1.0价格)
        for col in required_columns:
            if str(kdata[col].dtype) in ('bool', 'boolean') or (
                    kdata[col].dtype == object and any(
                        isinstance(_v, bool) or type(_v).__name__ == 'bool_'
                        for _v in kdata[col])):
                raise TypeError(f"列 {col} 含bool值拒绝冒充价格")
            if not pd.api.types.is_numeric_dtype(kdata[col]):
                raise TypeError(f"列 {col} 必须是数值类型，当前类型: {kdata[col].dtype}")

        # 检查空值/非有限:必需列NaN/inf直接拒绝,不警告放行
        null_counts = kdata[required_columns].isnull().sum()
        if null_counts.any():
            logger.warning(f"K线数据包含空值: {null_counts[null_counts > 0].to_dict()}")
            return False
        import numpy as _np
        if not _np.isfinite(kdata[required_columns].to_numpy(dtype=float)).all():
            logger.warning("K线数据包含非有限值")
            return False

        # 检查数据合理性
        invalid_high_low = (kdata['high'] < kdata['low']).sum()
        if invalid_high_low > 0:
            raise ValueError(f"发现 {invalid_high_low} 条记录的高价低于低价")

        # 检查数据范围合理性
        for col in required_columns:
            if (kdata[col] <= 0).any():
                raise ValueError(f"列 {col} 包含非正数值")

        # OHLC包含关系:open/close须∈[low,high]
        if ((kdata['open'] < kdata['low']) | (kdata['open'] > kdata['high'])
                | (kdata['close'] < kdata['low'])
                | (kdata['close'] > kdata['high'])).any():
            raise ValueError("K线OHLC包含关系非法(open/close不在[low,high]内)")

        # 身份全列互核+单标的(有身份列时;混票不得拼成一条序列算特征)
        _id_cols = [c for c in ('symbol', 'code', 'stock_code', 'ts_code', 'ticker')
                    if c in kdata.columns]
        _attrs = getattr(kdata, 'attrs', {}) or {}
        _attr_ids = [_attrs[c] for c in _id_cols + ['symbol', 'code', 'stock_code', 'ts_code']
                     if _attrs.get(c) is not None]
        if _id_cols or _attr_ids:
            from core.symbol_identity import identity_conflict, parse_symbol, a_share_market_code
            _keys = set()
            for _i in range(len(kdata)):
                _vals = [kdata[c].iloc[_i] for c in _id_cols] + _attr_ids
                if any(_v is None or (isinstance(_v, float) and _v != _v)
                       or str(_v).strip().lower() in ('', 'nan', 'none', '<na>', 'nat')
                       for _v in _vals) or identity_conflict(_vals):
                    raise ValueError("K线身份列空/冲突整批拒绝")
                _mkt = _code = None
                for _v in _vals:
                    _m, _c = parse_symbol(_v)
                    if _c:
                        _code = _c
                    if _m and _m != 'CONFLICT':
                        _mkt = _m
                if not _code:
                    raise ValueError("K线身份不可解析整批拒绝")
                if _mkt is None and len(_code) == 6 and _code.isdigit():
                    _mkt = a_share_market_code(_code)[0]
                _keys.add(f"{_code}.{_mkt}" if _mkt else _code)
            if len(_keys) != 1:
                raise ValueError(f"K线混票拒绝(多标的{sorted(_keys)[:5]})")

        # 日期:有日期列/DatetimeIndex时须可解析、严格递增、非未来(容差1天同全仓口径)
        _date_cols = [c for c in ('date', 'datetime', 'trade_date', 'timestamp')
                      if c in kdata.columns]
        _parsed_dates = {}
        for _dc in _date_cols:
            if any(isinstance(_v, bool) for _v in kdata[_dc]):
                raise ValueError(f"K线日期列{_dc}含bool拒绝")
            _t = pd.to_datetime(kdata[_dc], errors='coerce')
            if _t.isna().any():
                raise ValueError(f"K线日期列{_dc}含不可解析日期拒绝")
            _idx = pd.DatetimeIndex(_t)
            if _idx.tz is not None:
                _idx = _idx.tz_localize(None)
            _parsed_dates[_dc] = _idx
        _index_dates = None
        if isinstance(kdata.index, pd.DatetimeIndex) and len(kdata):
            if kdata.index.isna().any():
                raise ValueError("K线DatetimeIndex含NaT拒绝")
            _index_dates = (kdata.index.tz_localize(None)
                            if kdata.index.tz is not None else kdata.index)
        _all_date_series = list(_parsed_dates.values()) + (
            [_index_dates] if _index_dates is not None else [])
        for _idx in _all_date_series:
            if not _idx.is_monotonic_increasing or _idx.has_duplicates:
                raise ValueError("K线日期须严格递增(乱序/重复拒绝)")
            from core.future_gate import axis_has_future as _ahf221
            if _ahf221(_idx):
                raise ValueError("K线含未来日期拒绝")
        if len(_all_date_series) > 1:
            _first = _all_date_series[0]
            for _other in _all_date_series[1:]:
                if not ((_other == _first)
                        | (_other.normalize() == _first.normalize())).all():
                    raise ValueError("K线多日期列/索引冲突拒绝")

        # 检查数据大小限制
        max_rows = 10000  # 限制最大行数
        if len(kdata) > max_rows:
            logger.warning(f"数据行数({len(kdata)})超过建议最大值({max_rows})")

        return True

    @staticmethod
    def _canonical_key_repr(value, _depth=0) -> str:
        """参数规范序列化:类型标签+dict键排序+字符串引号,拼接碰撞不可能
        (如 a='1_b_2' 与 a=1,b=2 旧拼接同键)。"""
        if _depth > 8:
            return f"<deep:{type(value).__name__}>"
        if value is None:
            return 'null'
        if isinstance(value, bool):
            return f"bool:{value}"
        if isinstance(value, (int, float)):
            return f"num:{value!r}"
        if isinstance(value, str):
            return f"str:{value!r}"
        if isinstance(value, dict):
            _items = sorted(value.items(), key=lambda kv: repr(kv[0]))
            return 'dict:{' + ','.join(
                f"{AIPredictionService._canonical_key_repr(k, _depth + 1)}="
                f"{AIPredictionService._canonical_key_repr(v, _depth + 1)}"
                for k, v in _items) + '}'
        if isinstance(value, (list, tuple)):
            _tag = 'list' if isinstance(value, list) else 'tuple'
            return _tag + ':[' + ','.join(
                AIPredictionService._canonical_key_repr(v, _depth + 1)
                for v in value) + ']'
        if isinstance(value, (set, frozenset)):
            return 'set:{' + ','.join(sorted(
                AIPredictionService._canonical_key_repr(v, _depth + 1)
                for v in value)) + '}'
        _val = getattr(value, 'value', None)
        if _val is not None and type(value).__module__ != 'builtins':
            return f"enum:{type(value).__module__}.{type(value).__qualname__}:{_val!r}"
        return f"obj:{type(value).__module__}.{type(value).__qualname__}:{value!r}"

    def _model_identity_fingerprint(self) -> str:
        """模型身份指纹:配置+各模型类型/版本/元数据+权重数组哈希(有界)。
        重训/换模型不命中旧预测缓存。"""
        _parts = [self._canonical_key_repr(getattr(self, 'model_config', {}) or {})]
        _models = getattr(self, '_models', {}) or {}
        _meta = getattr(self, '_model_metadata', {}) or {}
        for _k in sorted(_models, key=lambda x: str(x)):
            _m = _models[_k]
            _desc = [str(_k)]
            if isinstance(_m, str) or _m is None:
                _desc.append(repr(_m))
            else:
                _desc.append(f"{type(_m).__module__}.{type(_m).__qualname__}")
                for _attr in ('version', 'model_version', 'trained_at',
                              'created_at', 'n_estimators', 'random_state'):
                    if hasattr(_m, _attr):
                        _desc.append(f"{_attr}={getattr(_m, _attr)!r}")
                for _attr in ('coef_', 'feature_importances_', 'intercept_'):
                    _arr = getattr(_m, _attr, None)
                    if _arr is not None:
                        try:
                            _bytes = np.asarray(_arr, dtype=float).tobytes()
                            if len(_bytes) <= 10 * 1024 * 1024:
                                _desc.append(
                                    f"{_attr}:" + hashlib.sha256(_bytes).hexdigest()[:16])
                        except Exception:
                            _desc.append(f"{_attr}:unhashable")
            _desc.append(self._canonical_key_repr(_meta.get(_k, {})))
            _parts.append('|'.join(_desc))
        return hashlib.sha256('\n'.join(_parts).encode()).hexdigest()[:32]

    def _generate_cache_key(self, kdata: pd.DataFrame, method: str, **kwargs) -> str:
        """缓存键:数据全量哈希+列/类型+attrs降级标记+模型身份+规范参数。
        陈旧/半成品与新鲜数据、不同模型、拼接碰撞参数互不命中。"""
        try:
            _attrs = getattr(kdata, 'attrs', {}) or {}
            _attrs_part = {k: _attrs.get(k) for k in
                           ('degraded', 'stale', 'partial', 'error', 'complete',
                            'as_of', 'symbol', 'code', 'stock_code', 'ts_code',
                            'source', 'actual_source')
                           if k in _attrs}
            if len(kdata) > 0:
                try:
                    _content = hashlib.sha256(
                        pd.util.hash_pandas_object(kdata, index=True).values.tobytes()
                    ).hexdigest()
                except Exception:
                    return f"{method}_hashfailed_" + hashlib.sha256(
                        self._canonical_key_repr(
                            [method, kwargs, _attrs_part]).encode()
                    ).hexdigest()[:32]
            else:
                _content = 'empty'
            _payload = self._canonical_key_repr([
                method, list(kdata.columns),
                [str(d) for d in kdata.dtypes], list(kdata.shape),
                _content, _attrs_part, kwargs,
                self._model_identity_fingerprint()])
            return f"{method}_" + hashlib.sha256(
                _payload.encode('utf-8')).hexdigest()[:32]
        except Exception as e:
            logger.warning(f"生成缓存键失败: {e},标记hashfailed不入缓存")
            return f"{method}_hashfailed_{datetime.now().timestamp()}"

    def _check_cache_expiry_and_limit(self):
        """检查并清理过期缓存，强制执行缓存大小限制"""
        if not __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(self.cache_config.get('enable_cache', True), default=True):
            self._predictions_cache.clear(); self._cache_timestamps.clear()
            return
        import time, math as _math
        cache_ttl = self.cache_config.get('cache_ttl', 300)
        max_cache_size = self.cache_config.get('max_cache_size', 1000)
        # 配置上限:ttl<=24h、条数<=10000,域外回退默认并披露(不无界放大)
        if isinstance(cache_ttl, bool) or not isinstance(cache_ttl, (int, float)) or not _math.isfinite(cache_ttl) or not (0 < cache_ttl <= 86_400):
            logger.warning(f"cache_ttl域外回退300: {cache_ttl!r}")
            cache_ttl = 300
        if isinstance(max_cache_size, bool) or not isinstance(max_cache_size, int) or not (0 < max_cache_size <= 10_000):
            logger.warning(f"max_cache_size域外回退1000: {max_cache_size!r}")
            max_cache_size = 1000
        current_time = time.time()

        expired_keys = []
        for key, timestamp in self._cache_timestamps.items():
            if not is_fresh_ts(timestamp, cache_ttl, now=current_time):
                expired_keys.append(key)

        for key in expired_keys:
            if key in self._predictions_cache:
                del self._predictions_cache[key]
            if key in self._cache_timestamps:
                del self._cache_timestamps[key]

        if expired_keys:
            logger.debug(f"清理了 {len(expired_keys)} 个过期缓存项")

        if len(self._predictions_cache) > max_cache_size:
            sorted_keys = sorted(self._cache_timestamps.items(), key=lambda x: x[1])
            keys_to_remove = len(self._predictions_cache) - max_cache_size
            for key, _ in sorted_keys[:keys_to_remove]:
                if key in self._predictions_cache:
                    del self._predictions_cache[key]
                if key in self._cache_timestamps:
                    del self._cache_timestamps[key]
            logger.debug(f"缓存已满，移除了 {keys_to_remove} 个最旧的缓存项")

    def _initialize_models(self):
        """初始化预测模型"""
        try:
            # 加载预训练模型或创建新模型
            model_dir = Path("models/trained")
            model_dir.mkdir(exist_ok=True)

            dl_available = _check_dl_availability()
            logger.info(f"深度学习模块检查结果: _check_dl_availability()={dl_available}, DL_AVAILABLE={DL_AVAILABLE}, TENSORFLOW_AVAILABLE={TENSORFLOW_AVAILABLE}")

            if dl_available and DL_AVAILABLE:
                logger.info("深度学习模块可用，初始化AI预测模型")
                logger.info(f"GPU状态: {'启用' if self._gpu_enabled else '禁用'}")
                self._load_or_create_models()
            else:
                logger.warning(f"❌ 深度学习模块不可用，使用统计模型")
                logger.warning(f"  原因: _check_dl_availability()={dl_available}, DL_AVAILABLE={DL_AVAILABLE}")
                self._initialize_statistical_models()

        except Exception as e:
            logger.error(f" 模型初始化失败: {e}")
            import traceback
            logger.error(traceback.format_exc())
            logger.warning("AI模型文件缺失或损坏，这是正常的初次运行状态")
            logger.info("💡 系统将使用内置的统计模型作为回退方案，功能完全正常")
            logger.info("📁 如需使用深度学习模型，请确保 'models/trained/' 目录下有相应的模型文件")
            self._initialize_fallback_models()

    @staticmethod
    def _metadata_matches_type(metadata, pred_type) -> bool:
        """metadata声明的model_type与目标类型不符=串用,拒载;
        未声明类型放行但标注未声明(存量模型兼容)。"""
        if not metadata:
            return True
        declared = metadata.get('model_type') or metadata.get('task_type')
        return declared is None or str(declared) == str(pred_type)

    def _load_or_create_models(self):
        """加载或创建深度学习模型"""
        for pred_type in [PredictionType.PATTERN, PredictionType.TREND,
                          PredictionType.SENTIMENT, PredictionType.PRICE]:
            model_path = Path(f"models/trained/{pred_type}_model.h5")
            model_loaded = False
            if model_path.exists():
                try:
                    # 尝试加载TensorFlow模型
                    _check_dl_availability()
                    if TENSORFLOW_AVAILABLE:
                        import tensorflow as tf

                        if model_path.stat().st_size == 0:
                            logger.warning(f"{pred_type}模型文件为空")
                        else:
                            model = tf.keras.models.load_model(str(model_path))
                            if hasattr(model, 'predict'):
                                self._models[pred_type] = model
                                model_loaded = True
                                logger.info(f" 加载{pred_type}深度学习模型成功")
                            else:
                                logger.warning(f"{pred_type}模型缺少predict方法")
                    else:
                        with open(model_path, 'r', encoding='utf-8') as f:
                            model_data = json.load(f)
                            if model_data.get('model_type') == 'simplified':
                                self._models[pred_type] = model_data
                                self._model_metadata[pred_type] = model_data.get('model_info', {})
                                model_loaded = True
                                logger.info(f" 加载{pred_type}简化模型")
                            else:
                                logger.warning(f" 无法识别{pred_type}模型格式")

                except Exception as e:
                    logger.warning(f" 加载{pred_type}模型失败: {e}")

            if not model_loaded:
                active_path = self._get_active_model_path(pred_type)
                if active_path.exists():
                    model_obj, metadata = self._load_pickle_model(active_path)
                    if model_obj and not self._metadata_matches_type(metadata, pred_type):
                        logger.warning(f" {pred_type}激活模型metadata类型不符,拒载防串用")
                        model_obj = None
                    if model_obj:
                        self._models[pred_type] = model_obj
                        # metadata只归本类型:此前同一份写进四类key,
                        # 最后加载的类型覆盖全部,形态页拿到趋势/价格指标串用
                        self._model_metadata[pred_type] = metadata or {}
                        model_loaded = True
                        logger.info(f" 加载{pred_type}激活模型: {active_path}")

            if not model_loaded:
                pickle_path = self._find_latest_pickle_model(pred_type)
                if pickle_path:
                    model_obj, metadata = self._load_pickle_model(pickle_path)
                    if model_obj and not self._metadata_matches_type(metadata, pred_type):
                        logger.warning(f" {pred_type}增量模型metadata类型不符,拒载防串用")
                        model_obj = None
                    if model_obj:
                        self._models[pred_type] = model_obj
                        # metadata只归本类型:此前同一份写进四类key,
                        # 最后加载的类型覆盖全部,形态页拿到趋势/价格指标串用
                        self._model_metadata[pred_type] = metadata or {}
                        model_loaded = True
                        logger.info(f" 加载{pred_type}增量训练模型: {pickle_path.name}")

            if not model_loaded:
                self._models[pred_type] = None
                logger.warning(f" 加载{pred_type}模型失败，已标记为未初始化")

    def _initialize_statistical_models(self):
        """初始化统计模型"""
        logger.info("初始化统计预测模型")
        # 使用简单的统计方法作为后备
        for pred_type in [PredictionType.PATTERN, PredictionType.TREND,
                          PredictionType.SENTIMENT, PredictionType.PRICE]:
            self._models[pred_type] = "statistical"

    def _initialize_fallback_models(self):
        """初始化后备模型"""
        logger.info("初始化规则基础模型")
        for pred_type in [PredictionType.PATTERN, PredictionType.TREND,
                          PredictionType.SENTIMENT, PredictionType.PRICE]:
            self._models[pred_type] = "rule_based"

    def _find_latest_pickle_model(self, pred_type: str) -> Optional[Path]:
        """查找最近训练完成的.pkl模型"""
        model_dir = Path("models/trained")
        if not model_dir.exists():
            return None
        pattern = f"{pred_type}_*.pkl"
        candidates = list(model_dir.glob(pattern))
        if not candidates:
            return None
        import time as _time
        candidates=[p for p in candidates if p.stat().st_mtime <= _time.time()+60]
        if not candidates: return None
        candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        return candidates[0]

    def _load_pickle_model(self, pickle_path: Path) -> Tuple[Optional[Any], Optional[Dict[str, Any]]]:
        """加载由ModelTrainingService保存的.pkl模型"""
        try:
            with open(pickle_path, 'rb') as f:
                payload = safe_load(f)
            model_obj = payload.get('model')
            metadata = payload.get('metadata', {})
            return model_obj, metadata
        except Exception as e:
            logger.warning(f"加载pickle模型失败({pickle_path}): {e}")
            return None, None

    def _is_incremental_model(self, model: Any) -> bool:
        return IncrementalTrainingModel is not None and isinstance(model, IncrementalTrainingModel)

    def _get_active_model_path(self, pred_type: str) -> Path:
        return Path("models/trained/active") / f"{pred_type}.pkl"

    def _get_model_horizon(self, metadata: Optional[Dict[str, Any]]) -> int:
        if not metadata:
            return 5
        _v=metadata.get('prediction_horizon') if 'prediction_horizon' in metadata else (metadata.get('config') or {}).get('prediction_horizon',5) if isinstance(metadata,dict) else 5
        import math as _m
        if isinstance(_v,bool) or not isinstance(_v,(int,float)) or not _m.isfinite(_v) or int(_v)!=_v or not (1<=_v<=250):
            logger.warning(f"prediction_horizon非法回退5标降级: {_v!r}"); self.last_horizon_degraded=True; return 5
        return int(_v)

    def _build_incremental_feature_vector(self, kdata: pd.DataFrame,
                                          prediction_type: str,
                                          metadata: Optional[Dict[str, Any]]) -> Optional[np.ndarray]:
        if pd is None or kdata is None or kdata.empty:
            return None

        df = kdata.copy()
        df.columns = [str(col).lower() for col in df.columns]
        required = {'open', 'high', 'low', 'close'}
        if not required.issubset(df.columns):
            logger.warning(f"{prediction_type} 特征提取缺少必要列: {required - set(df.columns)}")
            return None

        if 'volume' not in df.columns:
            # 量能整列缺失不填0冒充量能平静,增量模型不可用走fallback
            logger.warning(f"{prediction_type} 增量特征缺volume列,拒绝构造")
            return None
        if len(df) < 21:
            # warmup不足大半特征为常数填充,拒绝冒充实测特征预测
            logger.warning(f"{prediction_type} 增量特征历史不足21根({len(df)}),拒绝构造")
            return None

        # 最新行核心列非有限/非正拒绝:fillna(0)会编造零波动平静行情出预测
        _latest = df.iloc[-1]
        for _c in ('open', 'high', 'low', 'close', 'volume'):
            _v = _latest[_c]
            if (isinstance(_v, bool) or not np.isfinite(float(_v)) or float(_v) <= 0):
                logger.warning(f"{prediction_type} 增量特征最新行{_c}非法({_v!r}),拒绝构造")
                return None
        close = df['close'].astype(float)
        volume = df['volume'].astype(float).replace(0, np.nan)
        high = df['high'].astype(float)
        low = df['low'].astype(float)
        open_price = df['open'].astype(float)

        feature_frame = pd.DataFrame(index=df.index)
        feature_frame['return_1'] = close.pct_change().fillna(0)
        feature_frame['return_5'] = close.pct_change(5).fillna(0)
        feature_frame['momentum_10'] = close.pct_change(10).fillna(0)
        feature_frame['price_change'] = close.diff().fillna(0)
        feature_frame['high_low_spread'] = ((high - low) / close.replace(0, np.nan)).fillna(0)
        feature_frame['close_open_ratio'] = ((close - open_price) / open_price.replace(0, np.nan)).fillna(0)
        feature_frame['volatility_5'] = close.pct_change().rolling(5).std().fillna(0)
        feature_frame['volatility_20'] = close.pct_change().rolling(20).std().fillna(0)
        feature_frame['sma_ratio_5_20'] = (close.rolling(5).mean() / (close.rolling(20).mean() + 1e-9)).fillna(1.0)
        feature_frame['ema_ratio_12_26'] = (close.ewm(span=12).mean() / (close.ewm(span=26).mean() + 1e-9)).fillna(1.0)
        feature_frame['volume_zscore'] = ((volume - volume.rolling(20).mean()) /
                                          (volume.rolling(20).std() + 1e-9)).fillna(0)
        feature_frame['volume_acceleration'] = volume.pct_change().fillna(0)
        feature_frame['bollinger_width'] = ((close.rolling(20).std() * 2) / close.replace(0, np.nan)).fillna(0)
        true_ranges = pd.concat([
            (high - low).abs(),
            (high - close.shift(1)).abs(),
            (low - close.shift(1)).abs()
        ], axis=1)
        feature_frame['avg_true_range'] = true_ranges.max(axis=1).fillna(0)

        # 推理不截尾:截尾是训练标签对齐,推理截尾使特征时点静默滞后horizon根

        # 逐列fillna后计数恒0是假标记:按原始OHLCV尾21根缺失真计数
        _tail = df[['open','high','low','close','volume']].tail(21).astype(float)
        _nan_ct = int((~np.isfinite(_tail.values)).sum())
        self.last_degraded_features = _nan_ct
        if _nan_ct > 0:
            # 必需窗口内任何缺失拒绝构造:0/1填充把缺失行情伪造成
            # 平静/中性特征且预测结果无degraded标记
            logger.warning(f"{prediction_type} 增量特征尾21根缺失{_nan_ct}格,拒绝构造")
            return None
        feature_frame = feature_frame.replace([np.inf, -np.inf], 0).fillna(0)
        if feature_frame.empty:
            return None

        latest_row = feature_frame.iloc[-1]
        return latest_row.to_numpy(dtype=np.float32)

    def predict_patterns(self, kdata: pd.DataFrame, patterns: List[Dict]) -> Dict[str, Any]:
        return self._stamp_attrs_degraded(
            self._predict_patterns_impl(kdata, patterns), kdata)

    def _predict_patterns_impl(self, kdata: pd.DataFrame, patterns: List[Dict]) -> Dict[str, Any]:
        """
        预测形态信号

        Args:
            kdata: K线数据
            patterns: 检测到的形态列表

        Returns:
            预测结果字典
        """
        # === 详细调试日志开始 ===
        logger.info("="*80)
        logger.info("AI预测服务 - predict_patterns 开始")
        logger.info(f" 输入数据: K线长度={len(kdata)}, 形态数量={len(patterns)}")
        logger.info(f" 当前模型配置: {self.model_config}")
        logger.info(f" 当前模型类型: {self.model_config.get('model_type', 'N/A')}")
        logger.info("="*80)
        # === 详细调试日志结束 ===

        try:
            # 验证输入数据
            if not self._validate_kdata(kdata):
                return self._get_fallback_pattern_prediction()

            if not patterns or not isinstance(patterns, list):
                logger.warning("形态列表为空，使用默认预测")
                patterns = []

            # 验证每个形态的结构
            valid_patterns = []
            for i, pattern in enumerate(patterns):
                if not isinstance(pattern, dict):
                    logger.warning(f"形态数据格式无效(索引{i})，不是字典类型，跳过")
                    continue

                # 检查必要字段，支持多种可能的字段名
                has_name = any(key in pattern for key in ['name', 'pattern_name', 'pattern_type'])
                if not has_name:
                    logger.warning(f"形态数据格式无效(索引{i})，缺少名称字段，跳过")
                    continue

                # 规范化字段名，确保有name字段供后续使用
                if 'name' not in pattern:
                    if 'pattern_name' in pattern:
                        pattern['name'] = pattern['pattern_name']
                    elif 'pattern_type' in pattern:
                        pattern['name'] = pattern['pattern_type']

                valid_patterns.append(pattern)

            # 用有效的形态替换原始列表
            patterns = valid_patterns
            logger.info(f"形态数据验证完成，有效形态数量: {len(patterns)}/{len(valid_patterns)}")

            cache_key = self._generate_cache_key(kdata, "predict_patterns", patterns=hashlib.sha256(repr(patterns).encode()).hexdigest()[:16])
            import time
            self._check_cache_expiry_and_limit()
            _cache_on = __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(self.cache_config.get('enable_cache', True), default=True)
            if _cache_on and '_hashfailed' not in cache_key and cache_key in self._predictions_cache:
                logger.debug(f"使用缓存的形态预测结果: {cache_key}")
                self._cache_hits += 1
                import copy as _copy
                return _copy.deepcopy(self._predictions_cache[cache_key])

            self._cache_misses += 1
            prediction = self._generate_pattern_prediction(kdata, patterns)
            if _cache_on and '_hashfailed' not in cache_key and not (isinstance(prediction, dict) and (__import__('core.bool_parsing', fromlist=['strict_bool']).strict_bool(prediction.get('degraded')) or __import__('core.bool_parsing', fromlist=['strict_bool']).strict_bool(prediction.get('insufficient_data')))):
                import copy as _copy
                self._predictions_cache[cache_key] = _copy.deepcopy(prediction)
                self._cache_timestamps[cache_key] = time.time()
                self._check_cache_expiry_and_limit()  # 写入后立即执行上限淘汰
            return prediction

        except Exception as e:
            logger.error(f"形态预测失败: {e}")
            logger.error(traceback.format_exc())
            return self._get_fallback_pattern_prediction()

    def predict_trend(self, kdata: pd.DataFrame, timeframe: int = 5) -> Dict[str, Any]:
        return self._stamp_attrs_degraded(
            self._predict_trend_impl(kdata, timeframe), kdata)

    def _predict_trend_impl(self, kdata: pd.DataFrame, timeframe: int = 5) -> Dict[str, Any]:
        """
        趋势预测

        Args:
            kdata: K线数据
            timeframe: 预测时间框架（天数）

        Returns:
            趋势预测结果
        """
        try:
            # 验证输入数据
            if not self._validate_kdata(kdata):
                raise ValueError("无效的K线数据")

            # 参数验证
            if not isinstance(timeframe, int) or timeframe < 1 or timeframe > 30:
                raise ValueError("预测时间框架必须在1-30天之间")

            if len(kdata) < timeframe * 2:
                raise ValueError(f"数据长度({len(kdata)})不足，至少需要{timeframe * 2}个数据点")

            model = self._models.get(PredictionType.TREND)

            if self._is_incremental_model(model):
                metadata = self._model_metadata.get(PredictionType.TREND, {})
                incremental_features = self._build_incremental_feature_vector(
                    kdata, PredictionType.TREND, metadata)
                if incremental_features is not None:
                    prediction = self._predict_with_incremental_model(model, incremental_features, PredictionType.TREND)
                    if prediction:
                        return prediction

            features = self._extract_trend_features(kdata)

            if model and model != "rule_based" and model != "statistical":
                # 使用深度学习模型
                prediction = self._predict_with_dl_model(model, features, PredictionType.TREND)
                if prediction:  # 确保预测结果不为None
                    return prediction

            if model == "statistical":
                # 使用统计模型
                prediction = self._predict_with_statistical_model(features, PredictionType.TREND)
                if prediction:
                    return prediction

            # 使用规则模型作为后备
            prediction = self._predict_with_rules(kdata, PredictionType.TREND)
            return prediction

        except Exception as e:
            logger.error(f"趋势预测失败: {e}")
            return self._get_fallback_trend_prediction()

    def predict_sentiment(self, kdata: pd.DataFrame, market_data: Dict = None) -> Dict[str, Any]:
        return self._stamp_attrs_degraded(
            self._predict_sentiment_impl(kdata, market_data), kdata)

    def _predict_sentiment_impl(self, kdata: pd.DataFrame, market_data: Dict = None) -> Dict[str, Any]:
        """
        情绪预测

        Args:
            kdata: K线数据
            market_data: 市场数据

        Returns:
            情绪预测结果
        """
        try:
            if not self._validate_kdata(kdata):
                raise ValueError("无效的K线数据")
            model = self._models.get(PredictionType.SENTIMENT)

            if self._is_incremental_model(model):
                metadata = self._model_metadata.get(PredictionType.SENTIMENT, {})
                incremental_features = self._build_incremental_feature_vector(
                    kdata, PredictionType.SENTIMENT, metadata)
                if incremental_features is not None:
                    prediction = self._predict_with_incremental_model(model, incremental_features, PredictionType.SENTIMENT)
                    if prediction:
                        return prediction

            features = self._extract_sentiment_features(kdata, market_data)

            if model and model != "rule_based" and model != "statistical":
                prediction = self._predict_with_dl_model(model, features, PredictionType.SENTIMENT)
            elif model == "statistical":
                prediction = self._predict_with_statistical_model(features, PredictionType.SENTIMENT)
            else:
                prediction = self._predict_sentiment_with_rules(kdata, market_data)

            return prediction

        except Exception as e:
            logger.error(f"情绪预测失败: {e}")
            return self._get_fallback_sentiment_prediction()

    def predict_price(self, kdata: pd.DataFrame, horizon: int = 5) -> Dict[str, Any]:
        return self._stamp_attrs_degraded(
            self._predict_price_impl(kdata, horizon), kdata)

    def _predict_price_impl(self, kdata: pd.DataFrame, horizon: int = 5) -> Dict[str, Any]:
        """
        价格预测

        Args:
            kdata: K线数据
            horizon: 预测时间范围（天数）

        Returns:
            价格预测结果
        """
        try:
            if not self._validate_kdata(kdata):
                raise ValueError("无效的K线数据")
            model = self._models.get(PredictionType.PRICE)

            if self._is_incremental_model(model):
                metadata = self._model_metadata.get(PredictionType.PRICE, {})
                incremental_features = self._build_incremental_feature_vector(
                    kdata, PredictionType.PRICE, metadata)
                if incremental_features is not None:
                    prediction = self._predict_with_incremental_model(model, incremental_features, PredictionType.PRICE)
                    if prediction:
                        prediction['horizon'] = horizon
                        return prediction

            features = self._extract_price_features(kdata)

            if model and model != "rule_based" and model != "statistical":
                # 使用深度学习模型
                prediction = self._predict_with_dl_model(model, features, PredictionType.PRICE)
                if prediction:  # 确保预测结果不为None
                    return prediction

            if model == "statistical":
                # 使用统计模型
                prediction = self._predict_with_statistical_model(features, PredictionType.PRICE)
                if prediction:
                    return prediction

            # 使用规则模型作为后备
            prediction = self._predict_price_with_rules(kdata, horizon)
            return prediction

        except Exception as e:
            logger.error(f"价格预测失败: {e}")
            return self._get_fallback_price_prediction()

    def assess_risk(self, kdata: pd.DataFrame, predictions: Dict = None) -> Dict[str, Any]:
        """
        风险评估

        Args:
            kdata: K线数据
            predictions: 其他预测结果

        Returns:
            风险评估结果
        """
        try:
            # 计算各种风险指标
            volatility_risk = self._calculate_volatility_risk(kdata)
            technical_risk = self._calculate_technical_risk(kdata)
            market_risk = self._calculate_market_risk(kdata)

            # 综合风险评估
            overall_risk = self._calculate_overall_risk(
                volatility_risk, technical_risk, market_risk, predictions
            )

            return {
                'overall_risk': overall_risk,
                'volatility_risk': volatility_risk,
                'technical_risk': technical_risk,
                'market_risk': market_risk,
                'risk_level': self._categorize_risk(overall_risk),
                'risk_factors': self._identify_risk_factors(kdata),
                'recommendations': self._get_risk_recommendations(self._categorize_risk(overall_risk), overall_risk)
            }

        except Exception as e:
            logger.error(f"风险评估失败: {e}")
            return self._get_fallback_risk_assessment()

    def _generate_pattern_prediction(self, kdata: pd.DataFrame, patterns: List[Dict]) -> Dict[str, Any]:
        """生成形态预测"""
        # === 详细调试日志 ===
        logger.info("_generate_pattern_prediction 开始")
        logger.info(f" 形态数量: {len(patterns)}")

        if not patterns:
            logger.warning("形态列表为空，调用 _predict_without_patterns")
            logger.info(f" 即将使用模型类型: {self.model_config.get('model_type', 'N/A')}")
            result = self._predict_without_patterns(kdata)
            logger.info(f" _predict_without_patterns 返回结果: {result}")
            return result
        # === 调试日志结束 ===

        # 验证每个形态的结构
        valid_patterns = []
        for i, pattern in enumerate(patterns):
            if not isinstance(pattern, dict):
                logger.warning(f"形态数据格式无效(索引{i})，不是字典类型，跳过")
                continue

            # 检查必要字段，支持多种可能的字段名
            has_name = any(key in pattern for key in ['name', 'pattern_name', 'pattern_type'])
            if not has_name:
                logger.warning(f"形态数据格式无效(索引{i})，缺少名称字段，跳过")
                continue

            # 规范化字段名，确保有name字段供后续使用
            if 'name' not in pattern:
                if 'pattern_name' in pattern:
                    pattern['name'] = pattern['pattern_name']
                elif 'pattern_type' in pattern:
                    pattern['name'] = pattern['pattern_type']

            valid_patterns.append(pattern)

        logger.info(f"有效形态数量: {len(valid_patterns)}")

        if not valid_patterns:
            logger.warning("没有有效的形态数据，使用无形态预测")
            return self._predict_without_patterns(kdata)

        buy_signals = [p for p in valid_patterns if p.get('signal_type') == 'bullish']
        sell_signals = [p for p in valid_patterns if p.get('signal_type') == 'bearish']
        incremental_model = self._models.get(PredictionType.PATTERN)
        if self._is_incremental_model(incremental_model):
            metadata = self._model_metadata.get(PredictionType.PATTERN, {})
            incremental_features = self._build_incremental_feature_vector(kdata, PredictionType.PATTERN, metadata)
            if incremental_features is not None:
                incremental_result = self._predict_with_incremental_model(
                    incremental_model,
                    incremental_features,
                    PredictionType.PATTERN
                )
                if incremental_result:
                    incremental_result.update({
                        'pattern_count': len(valid_patterns),
                        'bullish_signals': len(buy_signals),
                        'bearish_signals': len(sell_signals),
                        'prediction_type': PredictionType.PATTERN,
                        'timestamp': datetime.now().isoformat(),
                        'predictions_source': 'incremental_model'
                    })
                    incremental_result.setdefault('model_path', str(self._get_active_model_path(PredictionType.PATTERN)))
                    return incremental_result

        # === 关键修复：根据模型类型进行不同的形态预测 ===
        model_type = self.model_config.get('model_type', AIModelType.ENSEMBLE)
        logger.info(f" 有形态的预测，使用模型类型: {model_type}")

        # 分析形态信号强度
        buy_signals = [p for p in valid_patterns if p.get('signal_type') == 'bullish']
        sell_signals = [p for p in valid_patterns if p.get('signal_type') == 'bearish']

        # 计算基础形态统计
        pattern_analysis = {
            'total_patterns': len(valid_patterns),
            'bullish_signals': len(buy_signals),
            'bearish_signals': len(sell_signals),
            'avg_confidence': (float(np.mean([float(p['confidence']) for p in valid_patterns if isinstance(p.get('confidence'), (int, float)) and np.isfinite(float(p['confidence']))])) if any(isinstance(p.get('confidence'), (int, float)) and np.isfinite(float(p['confidence'])) for p in valid_patterns) else None)
        }

        # 根据模型类型进行不同的预测处理
        try:
            if model_type == AIModelType.DEEP_LEARNING:
                logger.info("使用深度学习模型处理形态预测...")
                result = self._predict_with_patterns_deep_learning(kdata, valid_patterns, pattern_analysis)
            elif model_type == AIModelType.STATISTICAL:
                logger.info("使用统计模型处理形态预测...")
                result = self._predict_with_patterns_statistical(kdata, valid_patterns, pattern_analysis)
            elif model_type == AIModelType.RULE_BASED:
                logger.info("使用规则模型处理形态预测...")
                result = self._predict_with_patterns_rule_based(kdata, valid_patterns, pattern_analysis)
            else:  # ENSEMBLE
                logger.info("使用集成模型处理形态预测...")
                result = self._predict_with_patterns_ensemble(kdata, valid_patterns, pattern_analysis)

            # 添加形态分析信息
            result.update({
                'pattern_count': len(valid_patterns),
                'bullish_signals': len(buy_signals),
                'bearish_signals': len(sell_signals),
                'prediction_type': PredictionType.PATTERN,
                'timestamp': datetime.now().isoformat()
            })

            logger.info(f" 形态预测完成:")
            logger.info(f"    方向: {result.get('direction', 'N/A')}")
            logger.info(f"    置信度: {result.get('confidence', 'N/A')}")
            logger.info(f"    模型类型: {result.get('model_type', 'N/A')}")

            return result

        except Exception as e:
            logger.error(f" 模型特定形态预测失败 ({model_type}): {e}")
            logger.error(traceback.format_exc())
            # 降级到通用形态分析
            return self._fallback_pattern_analysis(valid_patterns, buy_signals, sell_signals, pattern_analysis)

    def _predict_without_patterns(self, kdata: pd.DataFrame) -> Dict[str, Any]:
        """当形态列表为空时，根据模型类型进行预测"""
        # === 详细调试日志 ===
        logger.info("_predict_without_patterns 开始执行")
        model_type = self.model_config.get('model_type', AIModelType.ENSEMBLE)
        logger.info(f" 使用模型类型: {model_type}")
        logger.info(f" 完整模型配置: {self.model_config}")
        # === 调试日志结束 ===

        try:
            incremental_model = self._models.get(PredictionType.PATTERN)
            if self._is_incremental_model(incremental_model):
                metadata = self._model_metadata.get(PredictionType.PATTERN, {})
                incremental_features = self._build_incremental_feature_vector(
                    kdata, PredictionType.PATTERN, metadata)
                if incremental_features is not None:
                    result = self._predict_with_incremental_model(incremental_model, incremental_features, PredictionType.PATTERN)
                    if result:
                        result['model_path'] = 'incremental_without_patterns'
                        return result

            # 根据模型类型选择预测方法
            if model_type == AIModelType.DEEP_LEARNING:
                logger.info("调用深度学习模型预测...")
                result = self._predict_with_deep_learning(kdata)
                result['model_path'] = 'deep_learning_without_patterns'
            elif model_type == AIModelType.STATISTICAL:
                logger.info("调用统计模型预测...")
                result = self._predict_with_statistical_method(kdata)
                result['model_path'] = 'statistical_without_patterns'
            elif model_type == AIModelType.RULE_BASED:
                logger.info("调用规则模型预测...")
                result = self._predict_with_rule_based_method(kdata)
                result['model_path'] = 'rule_based_without_patterns'
            else:  # ENSEMBLE
                logger.info("调用集成模型预测...")
                result = self._predict_with_ensemble_method(kdata)
                result['model_path'] = 'ensemble_without_patterns'

            # === 调试日志：预测结果 ===
            logger.info(f" {model_type} 预测完成:")
            logger.info(f"    方向: {result.get('direction', 'N/A')}")
            logger.info(f"    置信度: {result.get('confidence', 'N/A')}")
            logger.info(f"    模型类型: {result.get('model_type', 'N/A')}")
            logger.info(f"    模型路径: {result.get('model_path', 'N/A')}")
            # === 调试日志结束 ===

            return result

        except Exception as e:
            logger.error(f" 模型预测失败 ({model_type}): {e}")
            logger.error(traceback.format_exc())
            # 返回后备预测
            return self._get_fallback_pattern_prediction()

    def _extract_pattern_features(self, kdata: pd.DataFrame) -> np.ndarray:
        """提取用于无形态预测的技术特征"""
        features = []
        close_prices = kdata['close'].values
        high_prices = kdata['high'].values
        low_prices = kdata['low'].values
        volumes = kdata.get('volume', pd.Series([1]*len(kdata))).values

        # 价格特征
        ma5 = np.mean(close_prices[-5:]) if len(close_prices) >= 5 else close_prices[-1]
        ma10 = np.mean(close_prices[-10:]) if len(close_prices) >= 10 else close_prices[-1]
        ma20 = np.mean(close_prices[-20:]) if len(close_prices) >= 20 else close_prices[-1]

        features.extend([
            close_prices[-1] / ma5 - 1,  # 相对5日均线
            close_prices[-1] / ma10 - 1,  # 相对10日均线
            close_prices[-1] / ma20 - 1,  # 相对20日均线
            ma5 / ma20 - 1 if ma20 != 0 else 0,  # 短期趋势
        ])

        # 波动率特征
        if len(close_prices) >= 5:
            returns = np.diff(close_prices[-6:]) / close_prices[-6:-1]
            volatility = np.std(returns) if len(returns) > 1 else 0
            features.append(volatility)
        else:
            features.append(0)

        # 成交量特征
        if len(volumes) >= 5:
            vol_ma5 = np.mean(volumes[-5:])
            vol_ma20 = np.mean(volumes[-20:]) if len(volumes) >= 20 else vol_ma5
            vol_ratio = volumes[-1] / vol_ma5 - 1 if vol_ma5 != 0 else 0
            features.append(vol_ratio)
        else:
            features.append(0)

        return np.array(features)


    def _pattern_feature_dict(self, kdata: pd.DataFrame) -> Dict[str, float]:
        """命名特征字典 (批次7: _extract_pattern_features 返回
        ndarray, 三个预测方法却按 dict .get 取键, 恒崩/恒默认)。
        由真实 K 线计算动量/量能/波动/zscore/均线信号。"""
        if kdata is None or len(kdata) < 20 or 'close' not in kdata:
            raise ValueError('insufficient_data: kdata <20 bars/no close,不出中性预测')
        close = kdata['close'].astype(float).values
        if not np.isfinite(close).all() or (close <= 0).any():
            raise ValueError('insufficient_data: close non-finite/non-positive')
        _degraded = []
        if 'volume' not in kdata:
            _degraded.append('volume_missing')
        volume = (kdata['volume'].astype(float).values
                  if 'volume' in kdata else np.ones(len(close)))
        if not np.isfinite(volume).all() or (volume < 0).any():
            raise ValueError('insufficient_data: volume non-finite/negative')
        def _ma(n):
            return float(np.mean(close[-n:])) if len(close) >= n else float(close[-1])
        ma5, ma20 = _ma(5), _ma(20)
        rets = np.diff(close) / close[:-1] if len(close) > 1 else np.array([0.0])
        vol = float(np.std(rets[-20:])) if len(rets) else 0.0
        mean20, std20 = _ma(20), float(np.std(close[-20:])) if len(close) else 0.0
        vol_ma = float(np.mean(volume[-20:])) if len(volume) else 1.0
        momentum = float(close[-1] / close[-20] - 1) if len(close) >= 20 else 0.0
        if not vol_ma:
            _degraded.append('volume_strength_neutral_fill')
        if not std20:
            _degraded.append('pattern_strength_neutral_fill')
        if not (len(close) and np.max(close[-20:]) > np.min(close[-20:])):
            _degraded.append('support_resistance_neutral_fill')
        return {
            '_degraded_features': _degraded,
            'price_momentum': float(np.clip(0.5 + momentum * 2, 0, 1)),
            'volume_strength': float(np.clip(
                volume[-1] / vol_ma / 2 if vol_ma else 0.5, 0, 1)),
            'volatility_signal': float(np.clip(vol * 10, 0, 1)),
            # 真算:形态强度=偏离20日均线(以2倍标准差归一),支撑阻力=20日区间位置
            'pattern_strength': float(np.clip(
                0.5 + (close[-1] - ma20) / (2 * std20), 0, 1)) if std20 else 0.5,
            'support_resistance': float(np.clip(
                (close[-1] - np.min(close[-20:])) /
                (np.max(close[-20:]) - np.min(close[-20:])), 0, 1))
            if len(close) and np.max(close[-20:]) > np.min(close[-20:]) else 0.5,
            'ma_signal': float(np.clip((ma5 / ma20 - 1) * 20, -1, 1)) if ma20 else 0.0,
            'price_zscore': float((close[-1] - mean20) / std20) if std20 else 0.0,
            'volume_zscore': float(
                (volume[-1] - vol_ma) / np.std(volume[-20:]))
                if len(volume) >= 2 and np.std(volume[-20:]) else 0.0,
        }

    def _predict_with_deep_learning(self, kdata: pd.DataFrame) -> Dict[str, Any]:
        """深度学习模型预测"""
        logger.info("=== 深度学习模型预测开始 ===")
        
        # 获取GPU设备策略
        device = self.get_device_for_prediction()
        logger.info(f"使用设备: {device}")

        try:
            # 提取特征
            features = self._pattern_feature_dict(kdata)
            logger.info(f" 特征提取完成，特征数量: {len(features)}")

            # 准备特征数据
            _check_dl_availability()
            if TENSORFLOW_AVAILABLE:
                import tensorflow as tf
                # 将特征转换为TensorFlow张量并在指定设备上计算
                with tf.device(device):
                    # 创建特征张量
                    feature_values = np.array([
                        features.get('price_momentum', 0.5),
                        features.get('volume_strength', 0.5),
                        features.get('volatility_signal', 0.5),
                        features.get('pattern_strength', 0.5),
                        features.get('support_resistance', 0.5)
                    ])
                    
                    feature_tensor = tf.constant(feature_values.reshape(1, -1), dtype=tf.float32)

                    # 优先尝试使用真实训练模型预测；不可用则回退确定性规则特征均值（无随机噪声）
                    prediction_strength = None
                    real_model_used = False
                    model_obj = self._models.get(PredictionType.PATTERN)
                    if model_obj is not None and not isinstance(model_obj, str) and hasattr(model_obj, 'predict'):
                        try:
                            model_pred = np.asarray(model_obj.predict(feature_tensor)).flatten()
                            if model_pred.size > 0 and np.isfinite(model_pred).all():
                                prediction_strength = float(np.clip(np.mean(model_pred), 0, 1))
                                real_model_used = True
                                logger.info("  使用已加载的真实深度学习模型进行预测")
                        except Exception as e:
                            logger.warning(f"  已加载模型预测失败，尝试其他模型: {e}")

                    if prediction_strength is None:
                        # 只加载与 PATTERN 语义一致的模型; 此前拿 price/trend
                        # 模型吃 pattern 特征, 特征语义错配却标 real_model_used
                        from pathlib import Path as _Path
                        for _model_name in ("pattern_model.h5",):
                            _model_path = _Path("models/trained") / _model_name
                            if _model_path.exists() and _model_path.stat().st_size > 0:
                                try:
                                    _loaded_model = tf.keras.models.load_model(str(_model_path))
                                    _model_pred = np.asarray(_loaded_model.predict(feature_tensor)).flatten()
                                    if _model_pred.size > 0 and np.isfinite(_model_pred).all():
                                        prediction_strength = float(np.clip(np.mean(_model_pred), 0, 1))
                                        real_model_used = True
                                        logger.info(f"  加载真实模型 {_model_name} 预测成功")
                                        break
                                except Exception as e:
                                    logger.warning(f"  加载真实模型 {_model_name} 失败: {e}")

                    if prediction_strength is None:
                        # 规则特征均值（非深度学习模型输出，确定性，无随机噪声）
                        prediction_strength = float(tf.reduce_mean(feature_tensor).numpy())
                        logger.info("  深度学习模型不可用，使用规则特征均值（非深度学习模型输出）")

                    adjusted_strength = np.clip(prediction_strength, 0, 1)
            else:
                # 无 TF/无真模型: CPU 规则特征均值, 不是深度学习
                real_model_used = False
                prediction_strength = np.mean([
                    features.get('price_momentum', 0.5),
                    features.get('volume_strength', 0.5),
                    features.get('volatility_signal', 0.5)
                ])
                adjusted_strength = np.clip(prediction_strength, 0, 1)

            # 迭代101: NaN强度不得落入震荡冒充真实预测
            if not np.isfinite(adjusted_strength):
                return self._unknown_prediction('dl_strength_nonfinite', 'error')
            if adjusted_strength > 0.6:
                direction = "上涨"
                score = 0.65 + (adjusted_strength - 0.6) * 0.3
            elif adjusted_strength < 0.4:
                direction = "下跌"
                score = 0.65 + (0.4 - adjusted_strength) * 0.3
            else:
                direction = "震荡"
                score = 0.55 + abs(adjusted_strength - 0.5) * 0.2

            # 批次7: 无真模型时规则均值冒充 deep_learning 且编造
            # 置信度; 现如实标 rule_based, 置信度未校准=None, 数值叫 score
            result = {
                'direction': direction,
                'confidence': None,
                'score': float(score),
                'confidence_calibrated': False,
                'real_model_used': bool(real_model_used),
                'model_type': 'deep_learning' if real_model_used else 'rule_based',
                'device_used': device,
                'gpu_enabled': self._gpu_enabled,
                'prediction_type': PredictionType.PATTERN,
                'features_used': len([k for k in features if not k.startswith('_')]),
                'degraded': bool(features.get('_degraded_features')),
                'degraded_features': list(features.get('_degraded_features') or []),
                'dl_strength': prediction_strength,
                'random_factor': 0.0  # 已移除随机噪声（tf.random.normal），固定为 0 保持结果结构兼容
            }

            logger.info(f" 预测结果({result['model_type']}): {direction}, score: {score:.3f} (置信度未校准)")
            return result

        except Exception as e:
            logger.error(f" 深度学习预测失败: {e}")
            raise

    def _predict_with_statistical_method(self, kdata: pd.DataFrame) -> Dict[str, Any]:
        """统计模型预测"""
        logger.info("=== 统计模型预测开始 ===")

        try:
            # 计算统计指标
            features = self._pattern_feature_dict(kdata)
            logger.info(f" 统计特征提取完成")

            # 基于Z-score的统计分析
            price_zscore = features.get('price_zscore', 0)
            volume_zscore = features.get('volume_zscore', 0)

            # 统计决策规则
            if price_zscore > 1.5 and volume_zscore > 0.5:
                direction = "上涨"
                confidence = 0.70 + min(abs(price_zscore) * 0.1, 0.25)
            elif price_zscore < -1.5 and volume_zscore > 0.5:
                direction = "下跌"
                confidence = 0.70 + min(abs(price_zscore) * 0.1, 0.25)
            else:
                direction = "震荡"
                confidence = 0.60 + abs(price_zscore) * 0.05

            # score 封顶 [0,1] 并披露(未校准口径不变)
            _raw_score = float(confidence)
            _capped = not (0.0 <= _raw_score <= 1.0)
            confidence = min(1.0, max(0.0, _raw_score)) \
                if np.isfinite(_raw_score) else None
            result = {
                'direction': direction,
                'confidence': None,
                'score': confidence,
                'score_capped': _capped,
                'confidence_calibrated': False,
                'real_model_used': False,
                'model_type': 'statistical',
                'prediction_type': PredictionType.PATTERN,
                'price_zscore': price_zscore,
                'volume_zscore': volume_zscore,
                'features_used': len([k for k in features if not k.startswith('_')]),
                'degraded': bool(features.get('_degraded_features')),
                'degraded_features': list(features.get('_degraded_features') or [])
            }

            logger.info(f" 统计模型预测结果: {direction}, score: {confidence} (未校准)")
            return result

        except Exception as e:
            logger.error(f" 统计模型预测失败: {e}")
            raise

    def _predict_with_rule_based_method(self, kdata: pd.DataFrame) -> Dict[str, Any]:
        """规则模型预测"""
        logger.info("=== 规则模型预测开始 ===")

        try:
            features = self._pattern_feature_dict(kdata)
            logger.info(f" 规则特征提取完成")

            # 多重技术指标规则
            signals = []

            # 规则1: 均线信号
            if features.get('ma_signal', 0) > 0.5:
                signals.append(('bullish', 0.8))
            elif features.get('ma_signal', 0) < -0.5:
                signals.append(('bearish', 0.8))

            # 规则2: 成交量信号
            if features.get('volume_strength', 0) > 0.7:
                signals.append(('bullish', 0.6))

            # 规则3: 波动率信号
            if features.get('volatility_signal', 0) > 0.6:
                signals.append(('bearish', 0.7))

            # 综合判断
            bullish_weight = sum(w for s, w in signals if s == 'bullish')
            bearish_weight = sum(w for s, w in signals if s == 'bearish')

            if bullish_weight > bearish_weight and bullish_weight > 0.5:
                direction = "上涨"
                confidence = 0.75 + min(bullish_weight - bearish_weight, 0.2)
            elif bearish_weight > bullish_weight and bearish_weight > 0.5:
                direction = "下跌"
                confidence = 0.75 + min(bearish_weight - bullish_weight, 0.2)
            else:
                direction = "震荡"
                confidence = 0.65

            result = {
                'direction': direction,
                'confidence': None,
                'score': float(confidence),
                'confidence_calibrated': False,
                'real_model_used': False,
                'model_type': 'rule_based',
                'prediction_type': PredictionType.PATTERN,
                'signals_count': len(signals),
                'bullish_weight': bullish_weight,
                'bearish_weight': bearish_weight,
                'features_used': len([k for k in features if not k.startswith('_')]),
                'degraded': bool(features.get('_degraded_features')),
                'degraded_features': list(features.get('_degraded_features') or [])
            }

            logger.info(f" 规则模型预测结果: {direction}, score: {confidence:.3f} (未校准)")
            return result

        except Exception as e:
            logger.error(f" 规则模型预测失败: {e}")
            raise

    def _predict_with_ensemble_method(self, kdata: pd.DataFrame) -> Dict[str, Any]:
        """集成模型预测"""
        logger.info("=== 集成模型预测开始 ===")

        try:
            # 调用所有子模型
            logger.info("调用深度学习子模型...")
            dl_result = self._predict_with_deep_learning(kdata)

            logger.info("调用统计模型子模型...")
            stat_result = self._predict_with_statistical_method(kdata)

            logger.info("调用规则模型子模型...")
            rule_result = self._predict_with_rule_based_method(kdata)

            # 加权投票: 名义权重只给真模型; DL 实为规则时三路等权
            dl_real = __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(dl_result.get('real_model_used'))
            if dl_real:
                models = [(dl_result, 0.4), (stat_result, 0.35),
                          (rule_result, 0.25)]
            else:
                models = [(dl_result, 1 / 3), (stat_result, 1 / 3),
                          (rule_result, 1 / 3)]

            final_direction, final_score, direction_votes, vote_degraded = self._ensemble_vote(models)

            result = {
                'direction': final_direction,
                'confidence': None,
                'score': float(final_score) if final_score is not None else None,
                'degraded': vote_degraded,
                'insufficient_data': final_direction is None,
                'confidence_calibrated': False,
                'real_model_used': dl_real,
                'model_type': 'ensemble' if dl_real else 'rule_ensemble',
                'prediction_type': PredictionType.PATTERN,
                'sub_models': {
                    'deep_learning': dl_result,
                    'statistical': stat_result,
                    'rule_based': rule_result
                },
                'vote_weights': direction_votes
            }

            logger.info(f" 集成预测结果({result['model_type']}): {final_direction}, score: {final_score} (未校准)")
            return result

        except Exception as e:
            logger.error(f" 集成模型预测失败: {e}")
            raise

    def _extract_trend_features(self, kdata: pd.DataFrame) -> np.ndarray:
        """提取趋势预测特征"""
        features = []

        # 价格特征
        close_prices = kdata['close'].values
        features.extend([
            np.mean(close_prices[-5:]) / np.mean(close_prices[-20:]),  # 短期均线比率
            np.std(close_prices[-20:]) / np.mean(close_prices[-20:]),  # 波动率
            (close_prices[-1] - close_prices[-5]) / close_prices[-5],  # 5日涨幅
            (close_prices[-1] - close_prices[-20]) / close_prices[-20]  # 20日涨幅
        ])

        # 成交量特征
        if 'volume' in kdata.columns:
            volumes = kdata['volume'].values
            features.extend([
                np.mean(volumes[-5:]) / np.mean(volumes[-20:]),  # 成交量比率
                np.std(volumes[-20:]) / np.mean(volumes[-20:])   # 成交量波动
            ])

        return np.array(features)

    def _extract_sentiment_features(self, kdata: pd.DataFrame, market_data: Dict = None) -> np.ndarray:
        """提取情绪预测特征"""
        features = []

        # 技术情绪特征
        close_prices = kdata['close'].values
        high_prices = kdata['high'].values
        low_prices = kdata['low'].values

        # RSI近似计算
        price_changes = np.diff(close_prices[-21:])
        gains = np.where(price_changes > 0, price_changes, 0)
        losses = np.where(price_changes < 0, -price_changes, 0)
        avg_gain = np.mean(gains)
        avg_loss = np.mean(losses)
        rsi = 100 - (100 / (1 + avg_gain / (avg_loss + 1e-8)))

        features.extend([
            rsi / 100,  # 标准化RSI
            len([1 for i in range(-10, 0) if close_prices[i] > close_prices[i-1]]) / 10,  # 上涨天数比例
            np.mean(high_prices[-10:] - close_prices[-10:]) / np.mean(close_prices[-10:]),  # 上影线比例
            np.mean(close_prices[-10:] - low_prices[-10:]) / np.mean(close_prices[-10:])   # 下影线比例
        ])

        return np.array(features)

    def _extract_price_features(self, kdata: pd.DataFrame) -> np.ndarray:
        """提取价格预测特征"""
        features = []

        # OHLCV特征
        for col in ['open', 'high', 'low', 'close']:
            if col in kdata.columns:
                values = kdata[col].values[-20:]
                features.extend([
                    np.mean(values),
                    np.std(values),
                    values[-1] / values[0] - 1  # 20日收益率
                ])

        # 技术指标特征
        close_prices = kdata['close'].values
        ma5 = np.mean(close_prices[-5:])
        ma10 = np.mean(close_prices[-10:])
        ma20 = np.mean(close_prices[-20:])

        features.extend([
            close_prices[-1] / ma5 - 1,
            close_prices[-1] / ma10 - 1,
            close_prices[-1] / ma20 - 1,
            ma5 / ma20 - 1
        ])

        return np.array(features)

    def _predict_with_dl_model(self, model, features, prediction_type):
        """使用深度学习模型进行预测"""
        try:
            if self._is_incremental_model(model):
                return self._predict_with_incremental_model(model, features, prediction_type)

            # 检查是否是简化模型
            if isinstance(model, dict) and model.get('model_type') == 'simplified':
                return self._predict_with_simplified_model(model, features, prediction_type)

            # 否则使用TensorFlow模型
            _check_dl_availability()
            if TENSORFLOW_AVAILABLE and hasattr(model, 'predict'):
                # 获取模型期望的输入形状
                expected_input_dim = model.input_shape[-1] if hasattr(model, 'input_shape') else len(features)

                # 调整特征维度以匹配模型
                if len(features) != expected_input_dim:
                    logger.info(f"调整特征维度: {len(features)} -> {expected_input_dim}")
                    if len(features) < expected_input_dim:
                        # 如果特征太少，用均值填充
                        features = np.pad(features, (0, expected_input_dim - len(features)),
                                          mode='constant', constant_values=np.mean(features))
                    else:
                        # 如果特征太多，截取前N个
                        features = features[:expected_input_dim]

                prediction = model.predict(features.reshape(1, -1), verbose=0)
                confidence = float(np.max(prediction))
                predicted_class = int(np.argmax(prediction))

                # 根据预测类型返回结果
                return self._format_prediction_result(predicted_class, confidence, prediction_type)
            else:
                raise ValueError("Invalid model type for deep learning prediction")

        except Exception as e:
            logger.warning(f"深度学习预测失败: {e}")
            # 返回后备预测结果
            return self._unknown_prediction('dl_model_fallback', 'error')

    def _predict_with_incremental_model(self, model: 'IncrementalTrainingModel',
                                        features: np.ndarray,
                                        prediction_type: str) -> Dict[str, Any]:
        """使用增量训练模型进行预测"""
        try:
            feature_array = np.asarray(features, dtype=np.float32)
            if feature_array.ndim == 1:
                feature_array = feature_array.reshape(1, -1)
            predictions = model.predict(feature_array)

            if model.is_classifier:
                if isinstance(predictions[0], bool) or str(type(predictions[0]).__name__) == 'bool_':
                    return self._unknown_prediction('incremental_bool_class', 'error')
                predicted_class = int(predictions[0])
                proba = model.predict_proba(feature_array)
                confidence = float(np.max(proba)) if proba is not None and np.isfinite(np.asarray(proba, dtype=float)).all() else None  # 无概率/非有限不编造
                result = self._format_prediction_result(predicted_class, confidence, prediction_type)
                result['model_type'] = 'incremental_ml'
                result['feature_vector'] = feature_array.flatten().tolist()
                return result

            predicted_value = float(predictions[0])
            if not np.isfinite(predicted_value):
                return self._unknown_prediction('incremental_nonfinite', 'error')
            direction = "上涨" if predicted_value > 0 else ("下跌" if predicted_value < 0 else "震荡")
            score = min(abs(predicted_value) * 10, 0.9)  # 启发式强度,无0.3地板
            return {
                'direction': direction,
                'confidence': None, 'confidence_calibrated': False, 'score': score,
                'predicted_change': predicted_value,
                'model_type': 'incremental_regressor',
                'feature_vector': feature_array.flatten().tolist(),
                'timestamp': datetime.now().isoformat()
            }
        except Exception as e:
            logger.warning(f"增量模型预测失败: {e}")
            return self._unknown_prediction('incremental_fallback', 'error')

    def _predict_with_simplified_model(self, model, features, prediction_type):
        """使用简化模型进行预测"""
        try:
            # 简化预测逻辑：基于特征和模型权重
            model_info = model.get('model_info', {})
            expected_input_dim = model_info.get('input_features', len(features))

            # 调整特征维度以匹配模型
            if len(features) != expected_input_dim:
                logger.info(f"简化模型调整特征维度: {len(features)} -> {expected_input_dim}")
                if len(features) < expected_input_dim:
                    # 如果特征太少，用均值填充
                    features = np.pad(features, (0, expected_input_dim - len(features)),
                                      mode='constant', constant_values=np.mean(features) if len(features) > 0 else 0.0)
                else:
                    # 如果特征太多，截取前N个
                    features = features[:expected_input_dim]

            # 使用模型权重进行简单的线性组合预测
            weights = model.get('weights', {})
            layer1_weight_data = weights.get('layer1')
            if layer1_weight_data is None:
                logger.warning("简化模型缺少layer1权重，无法预测")
                return None
            layer1_weights = np.array(layer1_weight_data)

            if layer1_weights.shape[0] != len(features):
                layer1_weights = np.resize(layer1_weights, (len(features), 64))

            # 简化的前向传播
            try:
                hidden = np.tanh(np.dot(features, layer1_weights))
                output = np.mean(hidden) + 0.5  # 简化输出
            except Exception:
                # 前向计算失败:不合成中性0.5输出冒充震荡
                return None

            if not np.isfinite(output):
                return None  # NaN输出不包装成高分预测
            # 生成预测结果
            confidence = min(abs(output - 0.5) * 2, 0.9)  # 未校准评分,无0.3地板
            predicted_class = 1 if abs(output - 0.5) < 0.1 else (2 if output > 0.5 else 0)

            return self._format_prediction_result(predicted_class, confidence, prediction_type)

        except Exception as e:
            logger.warning(f"简化模型预测失败: {e}")
            return None

    def _format_prediction_result(self, predicted_class, confidence, prediction_type):
        """格式化预测结果"""
        class_names = {
            PredictionType.PATTERN: ['下降形态', '震荡形态', '上升形态'],
            PredictionType.TREND: ['下跌趋势', '横盘趋势', '上涨趋势'],
            PredictionType.SENTIMENT: ['悲观情绪', '中性情绪', '乐观情绪'],
            PredictionType.PRICE: ['价格下跌', '价格平稳', '价格上涨']
        }

        direction_map = {
            0: '下跌',
            1: '震荡',
            2: '上涨'
        }

        # 域校验:predicted_class 严格整数 0..2(bool/截断拒绝),
        # confidence 有限非 bool 且在 [0,1](域外不钳制冒充)
        if isinstance(predicted_class, bool) or not isinstance(predicted_class, (int, np.integer)) \
                or int(predicted_class) not in (0, 1, 2):
            return self._unknown_prediction('ai_model', 'error')
        predicted_class = int(predicted_class)
        if isinstance(confidence, bool) or not isinstance(confidence, (int, float, np.integer, np.floating)) \
                or not np.isfinite(float(confidence)) or not (0.0 <= float(confidence) <= 1.0):
            return self._unknown_prediction('ai_model', 'error')
        class_list = class_names.get(prediction_type, ['下跌', '震荡', '上涨'])
        predicted_label = class_list[predicted_class]
        direction = direction_map[predicted_class]

        return {
            'direction': direction,
            'confidence': None, 'score': float(confidence), 'confidence_calibrated': False,
            'predicted_class': predicted_class,
            'predicted_label': predicted_label,
            'model_type': 'ai_model',
            'timestamp': datetime.now().isoformat()
        }

    def _predict_with_statistical_model(self, features: np.ndarray, pred_type: str) -> Dict[str, Any]:
        """使用统计模型预测"""
        arr = np.asarray(features, dtype=float) if features is not None else np.array([])
        if arr.size == 0 or not np.isfinite(arr).all() or not np.any(arr):
            return self._unknown_prediction('statistical')
        feature_mean = np.mean(arr)
        feature_std = np.std(arr)

        if feature_mean > feature_std:
            direction = "上涨" if pred_type == PredictionType.TREND else "乐观"
            confidence = 0.6
        elif feature_mean < -feature_std:
            direction = "下跌" if pred_type == PredictionType.TREND else "悲观"
            confidence = 0.6
        else:
            direction = "震荡" if pred_type == PredictionType.TREND else "中性"
            confidence = 0.5

        return {
            'direction': direction,
            'confidence': None, 'confidence_calibrated': False,
            'score': confidence,
            'model_type': 'statistical'
        }

    def _predict_with_rules(self, kdata: pd.DataFrame, pred_type: str) -> Dict[str, Any]:
        """使用规则模型预测"""
        # 如果没有提供kdata，返回默认预测
        if kdata is None or kdata.empty:
            return self._unknown_prediction('rule_based_fallback')

        try:
            close_prices = kdata['close'].values

            # 确保有足够的数据
            if len(close_prices) < 10 or not np.isfinite(close_prices).all():
                return self._unknown_prediction('rule_based_insufficient_data')

            # 简单的技术分析规则
            ma5 = np.mean(close_prices[-5:])
            ma10 = np.mean(close_prices[-10:])
            current_price = close_prices[-1]

            if current_price > ma5 > ma10:
                direction = "上涨"
                confidence = 0.65
            elif current_price < ma5 < ma10:
                direction = "下跌"
                confidence = 0.65
            else:
                direction = "震荡"
                confidence = 0.5

            return {
                'direction': direction,
                'confidence': None, 'confidence_calibrated': False,
                'score': confidence,
                'model_type': 'rule_based'
            }
        except Exception as e:
            logger.warning(f"规则预测失败: {e}")
            return self._unknown_prediction('rule_based_error', 'error')

    def _predict_sentiment_with_rules(self, kdata: pd.DataFrame, market_data: Dict = None) -> Dict[str, Any]:
        """基于规则的情绪预测"""
        return self._predict_with_rules(kdata, PredictionType.SENTIMENT)

    def _predict_price_with_rules(self, kdata: pd.DataFrame, horizon: int) -> Dict[str, Any]:
        """基于规则的价格预测"""
        if kdata is None or len(kdata) < 10 or 'close' not in kdata.columns \
                or not np.isfinite(kdata['close'].to_numpy(dtype=float)).all():
            result = self._unknown_prediction('rule_based_insufficient_data')
            result.update({'current_price': None, 'target_low': None,
                           'target_high': None, 'target_range': 'N/A',
                           'horizon_days': horizon})
            return result
        current_price = float(kdata['close'].iloc[-1])
        close_prices = kdata['close'].values

        # 计算趋势
        trend = np.polyfit(range(len(close_prices[-10:])), close_prices[-10:], 1)[0]

        # 预测价格范围
        if trend > 0:
            target_low = current_price * 1.01
            target_high = current_price * 1.05
            direction = "上涨"
        elif trend < 0:
            target_low = current_price * 0.95
            target_high = current_price * 0.99
            direction = "下跌"
        else:
            target_low = current_price * 0.98
            target_high = current_price * 1.02
            direction = "震荡"

        return {
            'direction': direction,
            'current_price': current_price,
            'target_low': target_low,
            'target_high': target_high,
            'target_range': f"{target_low:.2f} - {target_high:.2f}",
            'horizon_days': horizon,
            'confidence': None, 'confidence_calibrated': False,
            'model_type': 'rule_based'
        }

    def _calculate_volatility_risk(self, kdata: pd.DataFrame) -> float:
        """计算波动率风险"""
        returns = kdata['close'].pct_change().dropna()
        volatility = returns.std() * np.sqrt(252)  # 年化波动率
        return min(volatility * 5, 1.0)  # 标准化到0-1

    def _calculate_technical_risk(self, kdata: pd.DataFrame) -> float:
        """计算技术面风险"""
        close_prices = kdata['close'].values

        # 计算最大回撤
        peak = np.maximum.accumulate(close_prices)
        drawdown = (close_prices - peak) / peak
        max_drawdown = abs(np.min(drawdown))

        return min(max_drawdown * 2, 1.0)

    def _calculate_market_risk(self, kdata: pd.DataFrame) -> float:
        """计算市场风险"""
        # 简化的市场风险评估
        volumes = kdata['volume'].values if 'volume' in kdata.columns else np.ones(len(kdata))
        vol_ratio = np.std(volumes[-10:]) / np.mean(volumes[-10:])
        return min(vol_ratio * 0.5, 1.0)

    def _calculate_overall_risk(self, vol_risk: float, tech_risk: float,
                                market_risk: float, predictions: Dict = None) -> float:
        """计算综合风险"""
        weights = [0.4, 0.4, 0.2]  # 波动率、技术面、市场风险权重
        risks = [vol_risk, tech_risk, market_risk]
        overall = np.average(risks, weights=weights)

        # 如果有预测结果，调整风险
        if predictions:
            confidence = predictions.get('confidence')
            if isinstance(confidence, (int, float)) and confidence < 0.5:
                overall *= 1.2  # 低置信度增加风险

        return min(overall, 1.0)

    def _categorize_risk(self, risk_score: float) -> str:
        """风险等级分类"""
        if risk_score < 0.3:
            return "低风险"
        elif risk_score < 0.6:
            return "中风险"
        else:
            return "高风险"

    def _identify_risk_factors(self, kdata: pd.DataFrame) -> List[str]:
        """识别风险因素"""
        factors = []

        # 检查技术指标风险
        close_prices = kdata['close'].values
        if len(close_prices) > 20:
            ma20 = np.mean(close_prices[-20:])
            if close_prices[-1] < ma20 * 0.95:
                factors.append("价格大幅低于均线")

        # 检查波动率风险
        returns = pd.Series(close_prices).pct_change().dropna()
        if returns.std() > 0.05:
            factors.append("高波动率")

        # 检查成交量异常
        if 'volume' in kdata.columns:
            volumes = kdata['volume'].values
            if len(volumes) > 10:
                vol_ratio = volumes[-1] / np.mean(volumes[-10:])
                if vol_ratio > 3:
                    factors.append("成交量异常放大")
                elif vol_ratio < 0.3:
                    factors.append("成交量异常萎缩")

        return factors if factors else ["无明显风险因素"]

    # 后备预测方法
    def _unknown_prediction(self, model_type: str, reason: str = 'insufficient_data') -> Dict[str, Any]:
        """无数据/数据不足/异常:方向未知+降级标注,不编造震荡/中性"""
        return {
            'direction': None, 'score': None,
            'confidence': None, 'confidence_calibrated': False,
            'degraded': True, 'insufficient_data': reason == 'insufficient_data',
            'status': reason, 'model_type': model_type,
            'timestamp': datetime.now().isoformat(),
        }

    def _ensemble_vote(self, models):
        """只计方向合法且未降级的子模型;无有效票/全零票/平票不编造方向"""
        votes = {'上涨': 0.0, '下跌': 0.0, '震荡': 0.0}
        total_score = 0.0; total_weight = 0.0; degraded = False; valid = 0
        for result, weight in models:
            if not isinstance(result, dict) or result.get('degraded') or result.get('insufficient_data'):
                degraded = True; continue
            direction = result.get('direction')
            score = result.get('score')
            if score is None:
                score = result.get('confidence')
            if direction not in votes or score is None:
                degraded = True; continue
            try:
                score = float(score)
            except (TypeError, ValueError):
                degraded = True; continue
            if not np.isfinite(score):
                degraded = True; continue
            votes[direction] += weight * score
            total_score += weight * score; total_weight += weight; valid += 1
        if valid == 0 or total_weight == 0 or max(votes.values()) <= 0:
            return None, None, votes, True
        top = max(votes.values())
        winners = [d for d, v in votes.items() if v == top]
        if len(winners) != 1:
            return None, total_score / total_weight, votes, True
        return winners[0], total_score / total_weight, votes, degraded

    def _get_fallback_pattern_prediction(self) -> Dict[str, Any]:
        """后备形态预测:样本不足/失败时方向未知,不编造震荡"""
        return {
            'direction': None,
            'insufficient_data': True,
            'degraded': True,
            'confidence': None, 'confidence_calibrated': False,
            'target_price': None,
            'time_horizon': '3-5个交易日',
            'pattern_count': 0,
            'signal_strength': None,
            'model_type': 'fallback',
            'timestamp': datetime.now().isoformat()
        }

    def _get_fallback_trend_prediction(self) -> Dict[str, Any]:
        """后备趋势预测:无数据方向未知,不编造震荡"""
        return self._unknown_prediction('fallback')

    def _get_fallback_sentiment_prediction(self) -> Dict[str, Any]:
        """后备情绪预测:无数据方向未知,不编造中性"""
        return self._unknown_prediction('fallback')

    def _get_fallback_price_prediction(self) -> Dict[str, Any]:
        """后备价格预测"""
        result = self._unknown_prediction('fallback')
        result.update({'current_price': None, 'target_low': None,
                       'target_high': None, 'target_range': 'N/A',
                       'horizon_days': 5})
        return result

    def _get_fallback_risk_assessment(self) -> Dict[str, Any]:
        """后备风险评估"""
        # 无数据不判中风险:未知+降级标注,消费方按最高风险/拒绝处理
        return {
            'overall_risk': None,
            'volatility_risk': None,
            'technical_risk': None,
            'market_risk': None,
            'risk_level': 'unknown',
            'degraded': True,
            'data_quality': 'insufficient_data',
            'risk_factors': ['数据不足,风险未评估'],
            'recommendations': ['谨慎操作', '充分准备']
        }

    def get_enhanced_model_info(self) -> Dict[str, Any]:
        """获取增强的模型信息"""
        return {
            'available_models': list(self._models.keys()),
            'model_types': {k: type(v).__name__ for k, v in self._models.items()},
            'deep_learning_available': DL_AVAILABLE,
            'tensorflow_available': TENSORFLOW_AVAILABLE,
            'config': __import__('copy').deepcopy(self.model_config),
            'cache_size': len(self._predictions_cache),
            'supported_predictions': [
                PredictionType.PATTERN, PredictionType.TREND, PredictionType.SENTIMENT,
                PredictionType.PRICE, PredictionType.RISK, PredictionType.EXECUTION_TIME,
                PredictionType.PARAMETER_OPTIMIZATION, PredictionType.VOLATILITY,
                PredictionType.CORRELATION, PredictionType.ANOMALY, PredictionType.MARKET_REGIME,
                PredictionType.LIQUIDITY, PredictionType.MOMENTUM, PredictionType.REVERSAL,
                PredictionType.SUPPORT_RESISTANCE, PredictionType.VOLUME_PROFILE, PredictionType.SEASONALITY
            ],
            'model_capabilities': {
                'advanced_algorithms': True,
                'multi_timeframe_analysis': True,
                'ensemble_methods': True,
                'real_time_prediction': True,
                'risk_assessment': True,
                'anomaly_detection': True,
                'seasonality_analysis': True,
                'correlation_analysis': True,
                'volume_analysis': True,
                'technical_indicators': True
            },
            'performance_metrics': self._get_model_performance_metrics()
        }

    def _get_model_performance_metrics(self) -> Dict[str, Any]:
        """获取模型性能指标（基于真实数据计算）"""
        try:
            # 修复：基于真实的预测缓存数据计算性能指标
            total_predictions = len(self._predictions_cache)
            
            # 计算真实的预测统计
            if total_predictions > 0:
                # 从缓存中提取预测结果，计算真实指标
                predictions_list = list(self._predictions_cache.values())
                
                # 计算平均置信度（基于真实预测结果）
                confidences = []
                successful_count = 0
                failed_count = 0
                
                for pred in predictions_list:
                    if isinstance(pred, dict):
                        confidence = pred.get('confidence', 0.0)
                        if isinstance(confidence, (int, float)):
                            confidences.append(confidence)
                        
                        # 判断成功/失败（基于置信度阈值0.7）
                        if isinstance(confidence,(int,float)) and confidence >= 0.7:
                            successful_count += 1
                        else:
                            failed_count += 1
                    else:
                        # 如果不是字典，尝试获取属性
                        try:
                            confidence = getattr(pred, 'confidence', 0.0)
                            if isinstance(confidence, (int, float)):
                                confidences.append(confidence)
                            if isinstance(confidence,(int,float)) and confidence >= 0.7:
                                successful_count += 1
                            else:
                                failed_count += 1
                        except Exception:
                            failed_count += 1
                
                # 计算真实指标
                _fin = [c for c in confidences if isinstance(c, (int, float)) and np.isfinite(float(c))]
                avg_confidence = float(np.mean(_fin)) if _fin else None
                # 准确率基于置信度阈值（>=0.7视为成功）
                accuracy = successful_count / total_predictions if total_predictions > 0 else 0.0
                
                # 计算缓存命中率（如果有缓存统计）
                cache_hit_rate = None  # 无统计=未知, 不编造
                if hasattr(self, '_cache_hits') and hasattr(self, '_cache_misses'):
                    total_cache_requests = self._cache_hits + self._cache_misses
                    if total_cache_requests > 0:
                        cache_hit_rate = self._cache_hits / total_cache_requests
            else:
                avg_confidence = None
                accuracy = None
                successful_count = 0
                failed_count = 0
                cache_hit_rate = None
            
            return {
                'prediction_accuracy': None,  # 未与真实结果比对, 未知
                'average_confidence': (max(0.0, min(1.0, avg_confidence)) if avg_confidence is not None else None),
                'response_time_ms': None,
                'cache_hit_rate': (max(0.0, min(1.0, cache_hit_rate)) if cache_hit_rate is not None else None),
                'model_uptime': None,
                'total_predictions': total_predictions,  # 真实数据
                'successful_predictions': None,  # 置信度占比不是成功数
                'failed_predictions': None
            }
        except Exception as e:
            logger.error(f"获取性能指标失败: {e}")
            # 返回默认值
            return {
                'prediction_accuracy': None,
                'average_confidence': None,
                'response_time_ms': None,
                'cache_hit_rate': None,
                'model_uptime': None,
                'total_predictions': None,
                'successful_predictions': None,
                'failed_predictions': None,
                'degraded': True,
            }

    def get_model_info(self) -> Dict[str, Any]:
        """获取模型信息（保持向后兼容）"""
        return {
            'available_models': list(self._models.keys()),
            'model_types': {k: type(v).__name__ for k, v in self._models.items()},
            'deep_learning_available': DL_AVAILABLE,
            'tensorflow_available': TENSORFLOW_AVAILABLE,
            'config': __import__('copy').deepcopy(self.model_config),
            'cache_size': len(self._predictions_cache)
        }

    def get_model_type_display_name(self, model_type: str) -> str:
        """获取模型类型的显示名称"""
        display_names = {
            'ensemble': '集成模型',
    'rule_ensemble': '规则集成(无真模型)',
            'deep_learning': '深度学习',
            'statistical': '统计模型',
            'rule_based': '规则模型'
        }
        return display_names.get(model_type, model_type)

    def validate_model_type(self, model_type: str) -> bool:
        """验证模型类型是否有效"""
        valid_types = [AIModelType.ENSEMBLE, AIModelType.DEEP_LEARNING,
                       AIModelType.STATISTICAL, AIModelType.RULE_BASED]
        return model_type in valid_types

    def reload_config(self) -> bool:
        """重新加载配置,返回成败不恒报成功"""
        try:
            ok = self._load_config_from_database()
            if ok:
                logger.info("AI预测服务配置已重新加载")
            return bool(ok)
        except Exception as e:
            self.last_load_error = str(e)
            logger.error(f"重新加载配置失败: {e}")
            return False

    def get_current_config(self) -> Dict[str, Any]:
        """获取当前有效配置(深拷贝)"""
        import copy as _c
        return _c.deepcopy({
            'model_config': self.model_config,
            'validation_config': self.validation_config,
            'feature_config': self.feature_config,
            'cache_config': self.cache_config,
            'logging_config': self.logging_config
        })

    def clear_cache(self):
        """清理预测缓存"""
        self._predictions_cache.clear()
        self._cache_timestamps.clear()
        logger.info("预测缓存已清理")

    def update_config(self, new_config: Dict[str, Any]) -> bool:
        """更新配置:白名单+有限性整批校验,失败抛错不半应用。"""
        if not isinstance(new_config,dict) or not new_config:
            raise ValueError('new_config须非空dict')
        _unknown=set(new_config)-set(self.model_config)
        if _unknown:
            raise ValueError(f'未知配置键: {sorted(_unknown)}')
        import copy as _c, math as _m
        def _finite(v):
            if isinstance(v,dict): return all(_finite(x) for x in v.values())
            if isinstance(v,(list,tuple)): return all(_finite(x) for x in v)
            return not (isinstance(v,float) and not _m.isfinite(v))
        if not _finite(new_config):
            raise ValueError('配置含非有限数值')
        # 数值域表:阈值类 0-1,计数/窗口/周期类正数有界,-999/12345 类越界整批拒绝
        _domains = {
            'confidence_threshold': (0.0, 1.0), 'default_confidence_threshold': (0.0, 1.0),
            'performance_threshold': (0.0, 1.0),
            'prediction_horizon': (1, 60), 'max_prediction_horizon': (1, 60),
            'feature_window': (1, 500), 'cache_size': (1, 10000),
            'max_cache_size': (1, 10000), 'model_update_interval': (1, 720),
            'min_data_points': (1, 100000), 'max_data_rows': (1, 10000000),
            'cache_ttl': (1, 86400),
        }
        def _validate(_k, _cur, _v):
            if isinstance(_cur, bool):
                if not isinstance(_v, bool):
                    raise ValueError(f'配置 {_k} 须bool')
                return
            if isinstance(_cur, dict):
                # 嵌套 dict 不得被 "false"/标量整体替换
                if not isinstance(_v, dict):
                    raise ValueError(f'配置 {_k} 须dict,拒绝标量替换')
                _unknown_nested = set(_v) - set(_cur)
                if _unknown_nested:
                    raise ValueError(f'配置 {_k} 未知嵌套键: {sorted(_unknown_nested)}')
                for _nk, _nv in _v.items():
                    _validate(f'{_k}.{_nk}', _cur[_nk], _nv)
                return
            if isinstance(_cur, (list, tuple)):
                if not isinstance(_v, (list, tuple)):
                    raise ValueError(f'配置 {_k} 须列表')
                return
            if isinstance(_cur, str):
                if not isinstance(_v, str) or not _v.strip():
                    raise ValueError(f'配置 {_k} 须非空字符串')
                if _k == 'model_type' and _v not in (
                        AIModelType.DEEP_LEARNING, AIModelType.ENSEMBLE,
                        AIModelType.STATISTICAL, AIModelType.RULE_BASED,
                        AIModelType.TRANSFORMER, AIModelType.LSTM, AIModelType.CNN):
                    raise ValueError(f'配置 model_type 非法: {_v!r}')
                return
            if isinstance(_cur, (int, float)):
                if isinstance(_v, bool) or not isinstance(_v, (int, float)) \
                        or not _m.isfinite(_v):
                    raise ValueError(f'配置 {_k} 须有限数值')
                if isinstance(_cur, int) and not isinstance(_v, int):
                    raise ValueError(f'配置 {_k} 须整数')
                _leaf = _k.rsplit('.', 1)[-1]
                if _leaf in _domains:
                    _lo, _hi = _domains[_leaf]
                    if not (_lo <= _v <= _hi):
                        raise ValueError(f'配置 {_k} 越界[{_lo},{_hi}]: {_v!r}')
                elif 'threshold' in _leaf or _leaf.endswith(('_rate', '_ratio')):
                    if not (0.0 <= _v <= 1.0):
                        raise ValueError(f'配置 {_k} 阈值须在[0,1]: {_v!r}')
                elif _cur >= 0 and _v < 0:
                    raise ValueError(f'配置 {_k} 不得为负: {_v!r}')
                elif abs(_v) > max(100000, abs(_cur) * 100):
                    raise ValueError(f'配置 {_k} 量级异常: {_v!r}')
                return
            # 当前值类型未知:新值类型须一致,不裸替换
            if type(_v) is not type(_cur):
                raise ValueError(f'配置 {_k} 类型须与现值一致')
        for _k, _v in new_config.items():
            _validate(_k, self.model_config.get(_k), _v)
        self.model_config.update(_c.deepcopy(new_config))
        logger.info(f"配置已更新: {new_config}")
        return True

    def get_prediction_capabilities(self) -> Dict[str, List[str]]:
        """获取预测能力列表"""
        return {
            '市场分析': [
                PredictionType.PATTERN,
                PredictionType.TREND,
                PredictionType.SENTIMENT,
                PredictionType.MARKET_REGIME
            ],
            '价格预测': [
                PredictionType.PRICE,
                PredictionType.VOLATILITY,
                PredictionType.SUPPORT_RESISTANCE
            ],
            '风险管理': [
                PredictionType.RISK,
                PredictionType.ANOMALY,
                PredictionType.LIQUIDITY
            ],
            '技术分析': [
                PredictionType.MOMENTUM,
                PredictionType.REVERSAL,
                PredictionType.VOLUME_PROFILE
            ],
            '时间分析': [
                PredictionType.SEASONALITY,
                PredictionType.CORRELATION
            ],
            '系统优化': [
                PredictionType.EXECUTION_TIME,
                PredictionType.PARAMETER_OPTIMIZATION
            ]
        }

    def batch_predict(self, requests: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """批量预测"""
        results = []

        for request in requests:
            try:
                prediction_type = request.get('type')
                data = request.get('data', {})

                result = self.predict(prediction_type, data)
                if result:
                    result['request_id'] = request.get('id', len(results))
                    results.append(result)
                else:
                    results.append({
                        'request_id': request.get('id', len(results)),
                        'error': f'预测失败: {prediction_type}',
                        'prediction_type': prediction_type
                    })

            except Exception as e:
                logger.error(f"批量预测中的单个请求失败: {e}")
                results.append({
                    'request_id': request.get('id', len(results)),
                    'error': str(e),
                    'prediction_type': request.get('type', 'unknown')
                })

        return results

    def validate_prediction_request(self, prediction_type: str, data: Dict[str, Any]) -> Dict[str, Any]:
        """验证预测请求"""
        validation_result = {
            'valid': True,
            'errors': [],
            'warnings': []
        }

        # 检查预测类型
        supported_types = [
            PredictionType.PATTERN, PredictionType.TREND, PredictionType.SENTIMENT,
            PredictionType.PRICE, PredictionType.RISK, PredictionType.RISK_FORECAST, PredictionType.EXECUTION_TIME,
            PredictionType.PARAMETER_OPTIMIZATION, PredictionType.VOLATILITY,
            PredictionType.CORRELATION, PredictionType.ANOMALY, PredictionType.MARKET_REGIME,
            PredictionType.LIQUIDITY, PredictionType.MOMENTUM, PredictionType.REVERSAL,
            PredictionType.SUPPORT_RESISTANCE, PredictionType.VOLUME_PROFILE, PredictionType.SEASONALITY
        ]

        if prediction_type not in supported_types:
            validation_result['valid'] = False
            validation_result['errors'].append(f"不支持的预测类型: {prediction_type}")

        # 检查数据要求
        if prediction_type in [PredictionType.PATTERN, PredictionType.TREND, PredictionType.SENTIMENT,
                               PredictionType.PRICE, PredictionType.VOLATILITY, PredictionType.ANOMALY,
                               PredictionType.MARKET_REGIME, PredictionType.LIQUIDITY, PredictionType.MOMENTUM,
                               PredictionType.REVERSAL, PredictionType.SUPPORT_RESISTANCE,
                               PredictionType.VOLUME_PROFILE, PredictionType.SEASONALITY]:
            if 'kdata' not in data:
                validation_result['valid'] = False
                validation_result['errors'].append("缺少必需的kdata参数")
            elif not isinstance(data['kdata'], pd.DataFrame):
                validation_result['valid'] = False
                validation_result['errors'].append("kdata必须是pandas DataFrame")
            elif data['kdata'].empty:
                validation_result['valid'] = False
                validation_result['errors'].append("kdata不能为空")

        if prediction_type == PredictionType.CORRELATION:
            if 'kdata1' not in data or 'kdata2' not in data:
                validation_result['valid'] = False
                validation_result['errors'].append("相关性预测需要kdata1和kdata2参数")

        return validation_result

    def dispose(self):
        self.clear_cache(); self._models.clear()
        try: super().dispose()
        except Exception: self._disposed=True; self._initialized=False
        logger.info("AI预测服务已清理")

    def _predict_with_patterns_deep_learning(self, kdata: pd.DataFrame, patterns: List[Dict], pattern_analysis: Dict) -> Dict[str, Any]:
        """深度学习模型的形态预测"""
        logger.info("=== 深度学习形态预测开始 ===")
        if pattern_analysis.get('avg_confidence') is None or not np.isfinite(float(pattern_analysis['avg_confidence'])) or not pattern_analysis.get('total_patterns'):
            return self._unknown_prediction('pattern_insufficient_data')

        # 提取形态特征
        pattern_features = self._extract_pattern_features_from_patterns(patterns)
        kdata_features = self._pattern_feature_dict(kdata)


        # 结合形态和K线特征
        combined_strength = (
            pattern_analysis['avg_confidence'] * 0.6 +
            kdata_features.get('price_momentum', 0.5) * 0.4
        )

        # 深度学习的复杂性模拟
        signal_bias = pattern_analysis['bullish_signals'] - pattern_analysis['bearish_signals']
        normalized_bias = signal_bias / max(pattern_analysis['total_patterns'], 1)

        # 添加神经网络的非线性
        neural_factor = np.tanh(normalized_bias * 2) * 0.3
        final_strength = np.clip(combined_strength + neural_factor, 0, 1)

        if final_strength > 0.65:
            direction = "上涨"
            confidence = 0.70 + (final_strength - 0.65) * 0.25
        elif final_strength < 0.35:
            direction = "下跌"
            confidence = 0.70 + (0.35 - final_strength) * 0.25
        else:
            direction = "震荡"
            confidence = 0.60 + abs(final_strength - 0.5) * 0.3

        # 批次7: tanh 公式不是神经网络, 不冒充 deep_learning
        result = {
            'direction': direction,
            'confidence': None,
            'score': float(confidence),
            'confidence_calibrated': False,
            'real_model_used': False,
            'model_type': 'rule_based',
            'model_path': 'rule_formula_with_patterns',
            'pattern_strength': combined_strength,
            'neural_factor': neural_factor,
            'signal_bias': signal_bias,
            'degraded': bool(kdata_features.get('_degraded_features')),
            'degraded_features': list(kdata_features.get('_degraded_features') or [])
        }

        logger.info(f" 规则公式形态预测结果: {direction}, score: {confidence:.3f} (未校准)")
        return result

    def _predict_with_patterns_statistical(self, kdata: pd.DataFrame, patterns: List[Dict], pattern_analysis: Dict) -> Dict[str, Any]:
        """统计模型的形态预测"""
        logger.info("=== 统计模型形态预测开始 ===")
        if pattern_analysis.get('avg_confidence') is None or not np.isfinite(float(pattern_analysis['avg_confidence'])) or not pattern_analysis.get('total_patterns'):
            return self._unknown_prediction('pattern_insufficient_data')

        # 统计分析方法
        pattern_confidence_std = np.std([p.get('confidence') or 0.0 for p in patterns])
        signal_ratio = pattern_analysis['bullish_signals'] / max(pattern_analysis['total_patterns'], 1)

        # 基于统计显著性检验
        if pattern_analysis['total_patterns'] > 10:
            # 大样本统计分析
            z_score = (signal_ratio - 0.5) / (pattern_confidence_std + 0.1)

            if z_score > 1.0 and signal_ratio > 0.6:
                direction = "上涨"
                confidence = 0.75 + min(abs(z_score) * 0.1, 0.2)
            elif z_score < -1.0 and signal_ratio < 0.4:
                direction = "下跌"
                confidence = 0.75 + min(abs(z_score) * 0.1, 0.2)
            else:
                direction = "震荡"
                confidence = 0.65 + abs(z_score) * 0.05
        else:
            # 小样本统计分析
            if signal_ratio > 0.7:
                direction = "上涨"
                confidence = 0.68 + signal_ratio * 0.2
            elif signal_ratio < 0.3:
                direction = "下跌"
                confidence = 0.68 + (1 - signal_ratio) * 0.2
            else:
                direction = "震荡"
                confidence = 0.62

            z_score = (signal_ratio - 0.5) * 2

        # score 封顶 [0,1] 并披露(未校准口径不变)
        _raw_score = float(confidence)
        _capped = not (0.0 <= _raw_score <= 1.0)
        confidence = min(1.0, max(0.0, _raw_score)) \
            if np.isfinite(_raw_score) else None
        result = {
            'direction': direction,
            'confidence': None,
            'score': confidence,
            'score_capped': _capped,
            'confidence_calibrated': False,
            'real_model_used': False,
            'model_type': 'statistical',
            'model_path': 'statistical_with_patterns',
            'z_score': z_score,
            'signal_ratio': signal_ratio,
            'confidence_std': pattern_confidence_std
        }

        logger.info(f" 统计模型形态预测结果: {direction}, score: {confidence} (未校准)")
        return result

    def _predict_with_patterns_rule_based(self, kdata: pd.DataFrame, patterns: List[Dict], pattern_analysis: Dict) -> Dict[str, Any]:
        """规则模型的形态预测"""
        logger.info("=== 规则模型形态预测开始 ===")
        if pattern_analysis.get('avg_confidence') is None or not np.isfinite(float(pattern_analysis['avg_confidence'])) or not pattern_analysis.get('total_patterns'):
            return self._unknown_prediction('pattern_insufficient_data')

        rules_score = 0
        rules_applied = []

        # 规则1: 强势形态比例
        bullish_ratio = pattern_analysis['bullish_signals'] / max(pattern_analysis['total_patterns'], 1)
        if bullish_ratio > 0.6:
            rules_score += 2
            rules_applied.append("强势看涨形态占比高")
        elif bullish_ratio < 0.3:
            rules_score -= 2
            rules_applied.append("强势看跌形态占比高")

        # 规则2: 形态密度
        pattern_density = pattern_analysis['total_patterns'] / len(kdata)
        if pattern_density > 0.05:  # 5%以上密度
            rules_score += 1
            rules_applied.append("形态密度较高")

        # 规则3: 平均置信度
        if pattern_analysis['avg_confidence'] > 0.8:
            rules_score += 1
            rules_applied.append("形态置信度高")
        elif pattern_analysis['avg_confidence'] < 0.5:
            rules_score -= 1
            rules_applied.append("形态置信度低")

        # 规则4: 信号一致性
        signal_consistency = abs(pattern_analysis['bullish_signals'] - pattern_analysis['bearish_signals'])
        if signal_consistency > pattern_analysis['total_patterns'] * 0.3:
            rules_score += 1
            rules_applied.append("信号方向一致性高")

        # 根据规则得分判断
        if rules_score >= 3:
            direction = "上涨"
            confidence = 0.80 + min(rules_score - 3, 2) * 0.05
        elif rules_score <= -2:
            direction = "下跌"
            confidence = 0.78 + min(abs(rules_score) - 2, 2) * 0.06
        else:
            direction = "震荡"
            confidence = 0.72 - abs(rules_score) * 0.02

        result = {
            'direction': direction,
            'confidence': None,
            'score': float(confidence),
            'confidence_calibrated': False,
            'real_model_used': False,
            'model_type': 'rule_based',
            'model_path': 'rule_based_with_patterns',
            'rules_score': rules_score,
            'rules_applied': rules_applied,
            'pattern_density': pattern_density
        }

        logger.info(f" 规则模型形态预测结果: {direction}, score: {confidence:.3f} (未校准)")
        logger.info(f" 应用规则: {rules_applied}")
        return result

    def _predict_with_patterns_ensemble(self, kdata: pd.DataFrame, patterns: List[Dict], pattern_analysis: Dict) -> Dict[str, Any]:
        """集成模型的形态预测"""
        logger.info("=== 集成模型形态预测开始 ===")

        # 调用所有子模型
        dl_result = self._predict_with_patterns_deep_learning(kdata, patterns, pattern_analysis)
        stat_result = self._predict_with_patterns_statistical(kdata, patterns, pattern_analysis)
        rule_result = self._predict_with_patterns_rule_based(kdata, patterns, pattern_analysis)

        # 三路均为规则/统计公式 (无真模型), 等权投票
        models = [(dl_result, 1 / 3), (stat_result, 1 / 3),
                  (rule_result, 1 / 3)]

        final_direction, final_score, direction_votes, vote_degraded = self._ensemble_vote(models)

        result = {
            'direction': final_direction,
            'confidence': None,
            'score': float(final_score) if final_score is not None else None,
            'degraded': vote_degraded,
            'insufficient_data': final_direction is None,
            'confidence_calibrated': False,
            'real_model_used': False,
            'model_type': 'rule_ensemble',
            'model_path': 'rule_ensemble_with_patterns',
            'sub_models': {
                'deep_learning': dl_result,
                'statistical': stat_result,
                'rule_based': rule_result
            },
            'vote_weights': direction_votes
        }

        logger.info(f" 规则集成形态预测结果: {final_direction}, score: {final_score} (未校准)")
        return result

    def _extract_pattern_features_from_patterns(self, patterns: List[Dict]) -> Dict[str, float]:
        """从形态列表中提取特征"""
        if not patterns:
            return {}

        # 计算形态统计特征
        confidences = [float(p['confidence']) for p in patterns if isinstance(p.get('confidence'), (int, float)) and np.isfinite(float(p['confidence']))]
        if not confidences:
            return {}
        signal_types = [p.get('signal_type', 'neutral') for p in patterns]

        return {
            'avg_confidence': np.mean(confidences),
            'confidence_std': np.std(confidences),
            'bullish_ratio': signal_types.count('bullish') / len(signal_types),
            'bearish_ratio': signal_types.count('bearish') / len(signal_types),
            'pattern_count': len(patterns),
            'max_confidence': np.max(confidences),
            'min_confidence': np.min(confidences)
        }

    def _fallback_pattern_analysis(self, valid_patterns: List[Dict], buy_signals: List[Dict], sell_signals: List[Dict], pattern_analysis: Dict) -> Dict[str, Any]:
        """降级后备形态分析"""
        logger.warning("使用后备形态分析")

        if not buy_signals and not sell_signals:
            return self._unknown_prediction('pattern_analysis_fallback')
        _avg = pattern_analysis.get('avg_confidence')
        if _avg is None or not np.isfinite(float(_avg)):
            return self._unknown_prediction('pattern_analysis_fallback')
        # 基于形态信号强度的简单预测
        if len(buy_signals) > len(sell_signals):
            direction = "上涨"
            confidence = min(pattern_analysis['avg_confidence'] + 0.1, 0.95)
        elif len(sell_signals) > len(buy_signals):
            direction = "下跌"
            confidence = min(pattern_analysis['avg_confidence'] + 0.1, 0.95)
        else:
            direction = "震荡"
            confidence = pattern_analysis['avg_confidence']

        return {
            'direction': direction,
            'confidence': None,
            'score': float(confidence),
            'confidence_calibrated': False,
            'real_model_used': False,
            'degraded': True,
            'model_type': 'pattern_analysis_fallback',
            'model_path': 'fallback_pattern_analysis',
            'prediction_type': PredictionType.PATTERN
        }

    def predict_execution_time(self, task_config: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """
        预测任务执行时间

        Args:
            task_config: 任务配置，包含：
                - task_type: 任务类型
                - data_size: 数据大小
                - record_count: 记录数量
                - batch_size: 批次大小
                - thread_count: 线程数
                - use_gpu: 是否使用GPU

        Returns:
            预测结果字典，包含：
                - predicted_time: 预测执行时间（秒）
                - confidence: 置信度
                - model_type: 使用的模型类型
                - feature_importance: 特征重要性
        """
        try:
            # 使用统一的ML库导入
            ml_libs = self._import_ml_libraries()
            if not ml_libs or not ml_libs.get('available', False):
                logger.warning("scikit-learn不可用，使用简单预测模型")
                return self._simple_execution_time_prediction(task_config)

            # 使用机器学习模型进行预测
            return self._ml_execution_time_prediction(task_config, ml_libs)

        except Exception as e:
            logger.error(f"执行时间预测失败: {e}")
            return self._simple_execution_time_prediction(task_config)

    def _ml_execution_time_prediction(self, task_config: Dict[str, Any], ml_libs: Dict[str, Any]) -> Dict[str, Any]:
        """使用机器学习模型预测执行时间"""
        try:
            # 提取特征
            features = self._extract_task_features(task_config)

            # 尝试加载预训练模型
            model_path = Path("cache/prediction_models/execution_time_model.joblib")
            if model_path.exists():
                try:
                    joblib = ml_libs['joblib']
                    model_data = joblib.load(model_path)
                    model = model_data['model']
                    scaler = model_data['scaler']
                    feature_names = model_data['feature_names']

                    # 标准化特征
                    features_scaled = scaler.transform([features])

                    # 预测
                    predicted_time = model.predict(features_scaled)[0]

                    # 计算置信度（基于模型性能）
                    r2_score = model_data.get('r2_score')  # R2拟合优度非置信度,缺失None

                    # 特征重要性
                    feature_importance = {}
                    if hasattr(model, 'feature_importances_'):
                        for name, importance in zip(feature_names, model.feature_importances_):
                            feature_importance[name] = float(importance)

                    return {
                        'predicted_time': max(predicted_time, 0.1),  # 最小0.1秒
                        'confidence': None, 'score': r2_score, 'r2_score': r2_score,
                        'confidence_calibrated': False,
                        'model_type': 'machine_learning',
                        'feature_importance': feature_importance,
                        'prediction_type': PredictionType.EXECUTION_TIME
                    }

                except Exception as e:
                    logger.warning(f"加载ML模型失败: {e}")

            # 如果没有预训练模型，使用简单预测
            return self._simple_execution_time_prediction(task_config)

        except Exception as e:
            logger.error(f"ML执行时间预测失败: {e}")
            return self._simple_execution_time_prediction(task_config)

    def _extract_task_features(self, task_config: Dict[str, Any]) -> List[float]:
        """提取任务特征"""
        features = []

        # 数据大小特征
        data_size = task_config.get('data_size', 1000)
        features.append(np.log10(max(data_size, 1)))

        # 记录数量特征
        record_count = task_config.get('record_count', 100)
        features.append(np.log10(max(record_count, 1)))

        # 批次大小特征
        batch_size = task_config.get('batch_size', 1000)
        features.append(np.log10(max(batch_size, 1)))

        # 线程数特征
        thread_count = task_config.get('thread_count', 1)
        features.append(float(thread_count))

        # GPU使用特征
        use_gpu = __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(task_config.get('use_gpu', False))
        features.append(1.0 if use_gpu else 0.0)

        # 数据复杂度特征
        data_complexity = task_config.get('data_complexity', 1.0)
        features.append(float(data_complexity))

        # 任务类型特征（编码）
        task_type = task_config.get('task_type', 'default')
        type_encoding = {
            'data_import': 1.0,
            'analysis': 2.0,
            'prediction': 3.0,
            'backtest': 4.0,
            'default': 0.0
        }
        features.append(type_encoding.get(task_type, 0.0))

        return features

    def _simple_execution_time_prediction(self, task_config: Dict[str, Any]) -> Dict[str, Any]:
        """简单的执行时间预测（基于经验公式）"""
        try:
            # 基础参数
            data_size = task_config.get('data_size', 1000)
            record_count = task_config.get('record_count', 100)
            batch_size = task_config.get('batch_size', 1000)
            thread_count = max(task_config.get('thread_count', 1), 1)
            use_gpu = __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(task_config.get('use_gpu', False))

            # 基础时间计算（每1000条记录约1秒）
            base_time = record_count / 1000.0

            # 数据大小影响（大数据处理更慢）
            size_factor = 1.0 + np.log10(max(data_size / 1000000, 1)) * 0.1

            # 批次大小影响（较小批次效率较低）
            batch_factor = 1.0 + max(0, (1000 - batch_size) / 1000) * 0.2

            # 线程数影响（多线程提升效率，但有上限）
            thread_factor = 1.0 / min(thread_count, 8) ** 0.7

            # GPU加速影响
            gpu_factor = 0.3 if use_gpu else 1.0

            # 计算预测时间
            predicted_time = base_time * size_factor * batch_factor * thread_factor * gpu_factor

            # 添加一些随机性和最小时间
            predicted_time = max(predicted_time, 0.1)

            return {
                'predicted_time': predicted_time,
                'confidence': None, 'score': None, 'confidence_calibrated': False,  # 常数先验未校准
                'model_type': 'simple_formula',
                'feature_importance': {
                    'record_count': 0.4,
                    'data_size': 0.2,
                    'thread_count': 0.2,
                    'batch_size': 0.1,
                    'use_gpu': 0.1
                },
                'prediction_type': PredictionType.EXECUTION_TIME
            }

        except Exception as e:
            logger.error(f"简单执行时间预测失败: {e}")
            return {
                'predicted_time': None, 'degraded': True, 'status': 'error',
                'confidence': None, 'score': None, 'confidence_calibrated': False,  # 常数先验未校准,不冒充置信度
                'model_type': 'fallback',
                'feature_importance': {},
                'prediction_type': PredictionType.EXECUTION_TIME
            }

    def predict_volatility(self, kdata: pd.DataFrame, horizon: int = 5) -> Dict[str, Any]:
        return self._stamp_attrs_degraded(
            self._predict_volatility_impl(kdata, horizon), kdata)

    def _predict_volatility_impl(self, kdata: pd.DataFrame, horizon: int = 5) -> Dict[str, Any]:
        """
        预测波动率

        Args:
            kdata: K线数据
            horizon: 预测时间范围（天数）

        Returns:
            波动率预测结果
        """
        try:
            if not self._validate_kdata(kdata):
                raise ValueError("无效的K线数据")

            # 计算历史波动率
            returns = kdata['close'].pct_change().dropna()

            # GARCH模型预测（简化版）
            historical_vol = returns.rolling(window=20).std() * np.sqrt(252)
            current_vol = historical_vol.iloc[-1]

            # 使用EWMA预测未来波动率
            lambda_param = 0.94
            ewma_vol = returns.ewm(alpha=1-lambda_param).std() * np.sqrt(252)
            predicted_vol = ewma_vol.iloc[-1]

            # 波动率聚类检测
            vol_regime = "高波动" if predicted_vol > current_vol * 1.2 else "低波动" if predicted_vol < current_vol * 0.8 else "正常波动"

            # 计算VIX指数（简化版）
            vix_estimate = predicted_vol * 100

            return {
                'predicted_volatility': float(predicted_vol),
                'current_volatility': float(current_vol),
                'volatility_regime': vol_regime,
                'vix_estimate': float(vix_estimate),
                'horizon_days': horizon,
                'confidence': None, 'score': None, 'confidence_calibrated': False,  # 常数先验未校准,不冒充置信度
                'model_type': 'garch_ewma',
                'prediction_type': PredictionType.VOLATILITY,
                'timestamp': datetime.now().isoformat()
            }

        except Exception as e:
            logger.error(f"波动率预测失败: {e}")
            return {
                'predicted_volatility': None,
                'current_volatility': None,
                'degraded': True, 'status': 'error',
                'volatility_regime': '未知',
                'vix_estimate': None,
                'horizon_days': horizon,
                'confidence': None, 'score': None, 'confidence_calibrated': False,  # 常数先验未校准,不冒充置信度
                'model_type': 'fallback'
            }

    def predict_correlation(self, kdata1: pd.DataFrame, kdata2: pd.DataFrame, window: int = 20) -> Dict[str, Any]:
        """
        预测相关性

        Args:
            kdata1: 第一个资产的K线数据
            kdata2: 第二个资产的K线数据
            window: 滚动窗口大小

        Returns:
            相关性预测结果
        """
        try:
            if not self._validate_kdata(kdata1) or not self._validate_kdata(kdata2):
                raise ValueError('无效的K线数据')
            # 计算收益率
            returns1 = kdata1['close'].pct_change().dropna()
            returns2 = kdata2['close'].pct_change().dropna()

            # 对齐时间序列
            aligned_returns = pd.concat([returns1, returns2], axis=1, join='inner')
            aligned_returns.columns = ['asset1', 'asset2']

            # 滚动相关性
            rolling_corr = aligned_returns['asset1'].rolling(window=window).corr(aligned_returns['asset2'])
            current_corr = rolling_corr.iloc[-1]

            # DCC-GARCH模型预测（简化版）
            # 使用指数加权移动平均预测未来相关性
            ewma_corr = rolling_corr.ewm(alpha=0.1).mean()
            predicted_corr = ewma_corr.iloc[-1]

            # 相关性稳定性分析
            corr_volatility = rolling_corr.rolling(window=10).std().iloc[-1]
            stability = "稳定" if corr_volatility < 0.1 else "不稳定"

            # 相关性强度分类
            if abs(predicted_corr) > 0.7:
                strength = "强相关"
            elif abs(predicted_corr) > 0.3:
                strength = "中等相关"
            else:
                strength = "弱相关"

            return {
                'predicted_correlation': float(predicted_corr),
                'current_correlation': float(current_corr),
                'correlation_strength': strength,
                'correlation_stability': stability,
                'correlation_volatility': float(corr_volatility),
                'window_size': window,
                'confidence': None, 'score': None, 'confidence_calibrated': False,  # 常数先验未校准,不冒充置信度
                'model_type': 'dcc_garch',
                'prediction_type': PredictionType.CORRELATION,
                'timestamp': datetime.now().isoformat()
            }

        except Exception as e:
            logger.error(f"相关性预测失败: {e}")
            return {
                'predicted_correlation': None,
                'current_correlation': None,
                'degraded': True, 'status': 'error',
                'correlation_strength': '未知',
                'correlation_stability': '未知',
                'confidence': None, 'score': None, 'confidence_calibrated': False,  # 常数先验未校准,不冒充置信度
                'model_type': 'fallback'
            }

    def detect_anomalies(self, kdata: pd.DataFrame, threshold: float = 2.0) -> Dict[str, Any]:
        """
        异常检测

        Args:
            kdata: K线数据
            threshold: 异常阈值（标准差倍数）

        Returns:
            异常检测结果
        """
        try:
            if not self._validate_kdata(kdata):
                raise ValueError('无效的K线数据')
            _close = pd.to_numeric(kdata['close'], errors='coerce') if 'close' in kdata.columns else None
            if _close is None or _close.map(lambda x: isinstance(x,bool)).any() or not np.isfinite(_close).all() or (_close <= 0).any():
                return {'status': 'error', 'message': 'close含NaN/Inf/非正,风险未评估',
                        'risk_level': 'unknown', 'risk_score': None, 'assessed': False, 'forecast_days': 0}
            # 计算收益率
            returns = _close.pct_change().dropna()
            if len(returns) < 19 or not np.isfinite(returns).all():
                return {'status': 'error', 'message': '有效收益样本不足,风险未评估',
                        'risk_level': 'unknown', 'risk_score': None, 'assessed': False, 'forecast_days': 0}

            # Z-score异常检测
            z_scores = np.abs((returns - returns.mean()) / returns.std())
            anomalies = z_scores > threshold

            # 成交量异常检测
            if 'volume' in kdata.columns:
                volume_z = np.abs((kdata['volume'] - kdata['volume'].mean()) / kdata['volume'].std())
                volume_anomalies = volume_z > threshold
            else:
                volume_anomalies = pd.Series([False] * len(kdata))

            # 价格跳空检测
            price_gaps = np.abs(kdata['open'] - kdata['close'].shift(1)) / kdata['close'].shift(1)
            gap_anomalies = price_gaps > 0.05  # 5%以上跳空

            # 综合异常评分
            anomaly_count = anomalies.sum() + volume_anomalies.sum() + gap_anomalies.sum()
            anomaly_ratio = anomaly_count / len(kdata)

            # 异常类型分析
            anomaly_types = []
            if anomalies.any():
                anomaly_types.append("收益率异常")
            if volume_anomalies.any():
                anomaly_types.append("成交量异常")
            if gap_anomalies.any():
                anomaly_types.append("价格跳空")

            # 风险等级
            if anomaly_ratio > 0.1:
                risk_level = "高风险"
            elif anomaly_ratio > 0.05:
                risk_level = "中风险"
            else:
                risk_level = "低风险"

            return {
                'anomaly_count': int(anomaly_count),
                'anomaly_ratio': float(anomaly_ratio),
                'anomaly_types': anomaly_types,
                'risk_level': risk_level,
                'threshold': threshold,
                'latest_anomaly': bool(anomalies.iloc[-1] if len(anomalies) > 0 else False),
                'confidence': None, 'score': None, 'confidence_calibrated': False,  # 常数先验未校准,不冒充置信度
                'model_type': 'statistical_anomaly',
                'prediction_type': PredictionType.ANOMALY,
                'timestamp': datetime.now().isoformat()
            }

        except Exception as e:
            logger.error(f"异常检测失败: {e}")
            return {
                'anomaly_count': None,
                'anomaly_ratio': None,
                'anomaly_types': [],
                'degraded': True, 'status': 'error',
                'risk_level': '未知',
                'confidence': None, 'score': None, 'confidence_calibrated': False,  # 常数先验未校准,不冒充置信度
                'model_type': 'fallback'
            }

    def predict_market_regime(self, kdata: pd.DataFrame) -> Dict[str, Any]:
        """
        预测市场状态

        Args:
            kdata: K线数据

        Returns:
            市场状态预测结果
        """
        try:
            if not self._validate_kdata(kdata):
                raise ValueError('无效的K线数据')
            # 计算市场指标
            returns = kdata['close'].pct_change().dropna()
            volatility = returns.rolling(window=20).std()

            # 趋势强度
            ma_short = kdata['close'].rolling(window=5).mean()
            ma_long = kdata['close'].rolling(window=20).mean()
            trend_strength = (ma_short - ma_long) / ma_long

            # 市场状态分类
            current_vol = volatility.iloc[-1]
            current_trend = trend_strength.iloc[-1]

            # 使用波动率分位数进行市场状态分类
            if current_vol > volatility.quantile(0.8):
                if abs(current_trend) > 0.02:
                    regime = "高波动趋势市"
                    regime_code = 3
                else:
                    regime = "高波动震荡市"
                    regime_code = 2
            elif current_vol < volatility.quantile(0.2):
                regime = "低波动市场"
                regime_code = 0
            else:
                if abs(current_trend) > 0.01:
                    regime = "正常趋势市"
                    regime_code = 1
                else:
                    regime = "正常震荡市"
                    regime_code = 1

            # 状态持续性预测
            regime_history = []
            for i in range(min(10, len(kdata))):
                idx = -(i+1)
                vol = volatility.iloc[idx]
                trend = trend_strength.iloc[idx]

                if vol > volatility.quantile(0.8):
                    if abs(trend) > 0.02:
                        regime_history.append(3)
                    else:
                        regime_history.append(2)
                elif vol < volatility.quantile(0.2):
                    regime_history.append(0)
                else:
                    regime_history.append(1)

            # 状态稳定性
            regime_changes = sum(1 for i in range(1, len(regime_history)) if regime_history[i] != regime_history[i-1])
            stability = "稳定" if regime_changes < 3 else "不稳定"

            return {
                'current_regime': regime,
                'regime_code': regime_code,
                'regime_stability': stability,
                'volatility_percentile': float(volatility.rank(pct=True).iloc[-1]),
                'trend_strength': float(current_trend),
                'regime_duration': len([r for r in regime_history if r == regime_code]),
                'confidence': None, 'score': None, 'confidence_calibrated': False,  # 常数先验未校准,不冒充置信度
                'model_type': 'volatility_quantile_regime',
                'prediction_type': PredictionType.MARKET_REGIME,
                'timestamp': datetime.now().isoformat()
            }

        except Exception as e:
            logger.error(f"市场状态预测失败: {e}")
            return {
                'current_regime': '未知',
                'regime_code': None,
                'degraded': True, 'status': 'error',
                'regime_stability': '未知',
                'confidence': None, 'score': None, 'confidence_calibrated': False,  # 常数先验未校准,不冒充置信度
                'model_type': 'fallback'
            }

    def predict_liquidity(self, kdata: pd.DataFrame) -> Dict[str, Any]:
        """
        预测流动性

        Args:
            kdata: K线数据

        Returns:
            流动性预测结果
        """
        try:
            if not self._validate_kdata(kdata):
                raise ValueError('无效的K线数据')
            # 计算流动性指标

            # Amihud非流动性比率
            if 'volume' in kdata.columns and (kdata['volume'] > 0).any():
                returns = kdata['close'].pct_change().abs()
                amihud_ratio = (returns / (kdata['volume'] * kdata['close'])).rolling(window=20).mean()
                current_amihud = amihud_ratio.iloc[-1]
            else:
                current_amihud = 0.001

            # 买卖价差估计（使用高低价差）
            bid_ask_spread = ((kdata['high'] - kdata['low']) / kdata['close']).rolling(window=20).mean()
            current_spread = bid_ask_spread.iloc[-1]

            # 价格冲击成本
            price_impact = np.sqrt(current_amihud * 10000)  # 标准化

            # 流动性等级分类
            if current_amihud < amihud_ratio.quantile(0.2):
                liquidity_level = "高流动性"
                liquidity_score = 5
            elif current_amihud < amihud_ratio.quantile(0.4):
                liquidity_level = "较高流动性"
                liquidity_score = 4
            elif current_amihud < amihud_ratio.quantile(0.6):
                liquidity_level = "中等流动性"
                liquidity_score = 3
            elif current_amihud < amihud_ratio.quantile(0.8):
                liquidity_level = "较低流动性"
                liquidity_score = 2
            else:
                liquidity_level = "低流动性"
                liquidity_score = 1

            # 流动性风险评估
            liquidity_risk = "低风险" if liquidity_score >= 4 else "中风险" if liquidity_score >= 3 else "高风险"

            return {
                'liquidity_level': liquidity_level,
                'liquidity_score': liquidity_score,
                'liquidity_risk': liquidity_risk,
                'amihud_ratio': float(current_amihud),
                'bid_ask_spread': float(current_spread),
                'price_impact': float(price_impact),
                'confidence': None, 'score': None, 'confidence_calibrated': False,  # 常数先验未校准,不冒充置信度
                'model_type': 'amihud_liquidity',
                'prediction_type': PredictionType.LIQUIDITY,
                'timestamp': datetime.now().isoformat()
            }

        except Exception as e:
            logger.error(f"流动性预测失败: {e}")
            return {
                'liquidity_level': '未知',
                'liquidity_score': None,
                'degraded': True, 'status': 'error',
                'liquidity_risk': '未知',
                'confidence': None, 'score': None, 'confidence_calibrated': False,  # 常数先验未校准,不冒充置信度
                'model_type': 'fallback'
            }

    def predict_momentum(self, kdata: pd.DataFrame, period: int = 14) -> Dict[str, Any]:
        """
        预测动量

        Args:
            kdata: K线数据
            period: 动量计算周期

        Returns:
            动量预测结果
        """
        try:
            if not self._validate_kdata(kdata):
                raise ValueError('无效的K线数据')
            # RSI动量指标
            delta = kdata['close'].diff()
            gain = (delta.where(delta > 0, 0)).rolling(window=period).mean()
            loss = (-delta.where(delta < 0, 0)).rolling(window=period).mean()
            rs = gain / loss
            rsi = 100 - (100 / (1 + rs))

            # MACD动量指标
            ema_12 = kdata['close'].ewm(span=12).mean()
            ema_26 = kdata['close'].ewm(span=26).mean()
            macd = ema_12 - ema_26
            signal = macd.ewm(span=9).mean()
            histogram = macd - signal

            # 价格动量
            price_momentum = (kdata['close'] / kdata['close'].shift(period) - 1) * 100

            # 成交量动量
            if 'volume' in kdata.columns:
                volume_momentum = (kdata['volume'] / kdata['volume'].rolling(window=period).mean() - 1) * 100
            else:
                volume_momentum = pd.Series([0] * len(kdata))

            # 综合动量评分
            current_rsi = rsi.iloc[-1]
            current_macd = macd.iloc[-1]
            current_signal = signal.iloc[-1]
            current_price_momentum = price_momentum.iloc[-1]
            current_volume_momentum = volume_momentum.iloc[-1]

            # 动量强度分类
            momentum_signals = []
            if current_rsi > 70:
                momentum_signals.append("RSI超买")
            elif current_rsi < 30:
                momentum_signals.append("RSI超卖")

            if current_macd > current_signal:
                momentum_signals.append("MACD金叉")
            else:
                momentum_signals.append("MACD死叉")

            if current_price_momentum > 5:
                momentum_signals.append("价格强势上涨")
            elif current_price_momentum < -5:
                momentum_signals.append("价格强势下跌")

            # 动量方向和强度
            momentum_score = (
                (current_rsi - 50) / 50 * 0.3 +
                np.sign(current_macd - current_signal) * 0.3 +
                np.tanh(current_price_momentum / 10) * 0.4
            )

            if momentum_score > 0.3:
                momentum_direction = "上涨动量"
            elif momentum_score < -0.3:
                momentum_direction = "下跌动量"
            else:
                momentum_direction = "动量平衡"

            return {
                'momentum_direction': momentum_direction,
                'momentum_score': float(momentum_score),
                'rsi': float(current_rsi),
                'macd': float(current_macd),
                'macd_signal': float(current_signal),
                'price_momentum': float(current_price_momentum),
                'volume_momentum': float(current_volume_momentum),
                'momentum_signals': momentum_signals,
                'period': period,
                'confidence': None, 'score': None, 'confidence_calibrated': False,  # 常数先验未校准,不冒充置信度
                'model_type': 'technical_momentum',
                'prediction_type': PredictionType.MOMENTUM,
                'timestamp': datetime.now().isoformat()
            }

        except Exception as e:
            logger.error(f"动量预测失败: {e}")
            return {
                'momentum_direction': '未知',
                'momentum_score': None,
                'degraded': True, 'status': 'error',
                'momentum_signals': [],
                'confidence': None, 'score': None, 'confidence_calibrated': False,  # 常数先验未校准,不冒充置信度
                'model_type': 'fallback'
            }

    def predict_reversal(self, kdata: pd.DataFrame) -> Dict[str, Any]:
        """
        预测反转

        Args:
            kdata: K线数据

        Returns:
            反转预测结果
        """
        try:
            if not self._validate_kdata(kdata):
                raise ValueError('无效的K线数据')
            # 反转信号检测
            reversal_signals = []
            reversal_score = 0

            # 1. 背离检测
            close_prices = kdata['close'].values
            if len(close_prices) >= 20:
                # 价格新高但RSI未创新高（顶背离）
                delta = pd.Series(close_prices).diff()
                gain = (delta.where(delta > 0, 0)).rolling(window=14).mean()
                loss = (-delta.where(delta < 0, 0)).rolling(window=14).mean()
                rsi = 100 - (100 / (1 + gain / loss))

                recent_price_high = close_prices[-5:].max()
                recent_rsi_high = rsi.iloc[-5:].max()

                if (recent_price_high == close_prices[-1] and
                        recent_rsi_high < rsi.iloc[-10:-5].max()):
                    reversal_signals.append("顶背离")
                    reversal_score -= 2

                # 价格新低但RSI未创新低（底背离）
                recent_price_low = close_prices[-5:].min()
                recent_rsi_low = rsi.iloc[-5:].min()

                if (recent_price_low == close_prices[-1] and
                        recent_rsi_low > rsi.iloc[-10:-5].min()):
                    reversal_signals.append("底背离")
                    reversal_score += 2

            # 2. 极端情绪检测
            returns = pd.Series(close_prices).pct_change().dropna()
            if len(returns) >= 10:
                recent_returns = returns.iloc[-5:]
                if all(r > 0.02 for r in recent_returns):  # 连续5天涨幅超2%
                    reversal_signals.append("连续大涨")
                    reversal_score -= 1
                elif all(r < -0.02 for r in recent_returns):  # 连续5天跌幅超2%
                    reversal_signals.append("连续大跌")
                    reversal_score += 1

            # 3. 成交量异常
            if 'volume' in kdata.columns:
                volume_ma = kdata['volume'].rolling(window=20).mean()
                current_volume = kdata['volume'].iloc[-1]
                if current_volume > volume_ma.iloc[-1] * 2:
                    reversal_signals.append("成交量放大")
                    reversal_score += 0.5 if returns.iloc[-1] < 0 else -0.5

            # 4. 支撑阻力位测试
            high_prices = kdata['high'].values
            low_prices = kdata['low'].values

            if len(high_prices) >= 20:
                resistance_level = np.percentile(high_prices[-20:], 95)
                support_level = np.percentile(low_prices[-20:], 5)
                current_price = close_prices[-1]

                if current_price >= resistance_level * 0.98:
                    reversal_signals.append("接近阻力位")
                    reversal_score -= 1
                elif current_price <= support_level * 1.02:
                    reversal_signals.append("接近支撑位")
                    reversal_score += 1

            # 反转概率计算
            reversal_probability = 1 / (1 + np.exp(-reversal_score))  # Sigmoid函数

            # 反转方向和强度
            if reversal_score > 1:
                reversal_direction = "向上反转"
                reversal_strength = "强"
            elif reversal_score > 0.5:
                reversal_direction = "向上反转"
                reversal_strength = "中"
            elif reversal_score < -1:
                reversal_direction = "向下反转"
                reversal_strength = "强"
            elif reversal_score < -0.5:
                reversal_direction = "向下反转"
                reversal_strength = "中"
            else:
                reversal_direction = "无明显反转"
                reversal_strength = "弱"

            return {
                'reversal_direction': reversal_direction,
                'reversal_strength': reversal_strength,
                'reversal_score_sigmoid': float(reversal_probability),  # 规则分sigmoid未校准,非概率
                'reversal_score': float(reversal_score),
                'reversal_signals': reversal_signals,
                'confidence': None, 'score': None, 'confidence_calibrated': False,  # 常数先验未校准,不冒充置信度
                'model_type': 'technical_reversal',
                'prediction_type': PredictionType.REVERSAL,
                'timestamp': datetime.now().isoformat()
            }

        except Exception as e:
            logger.error(f"反转预测失败: {e}")
            return {
                'reversal_direction': '未知',
                'reversal_strength': '未知',
                'reversal_score_sigmoid': None,  # 兜底不编造0.5
                'reversal_signals': [],
                'confidence': None, 'score': None, 'confidence_calibrated': False,  # 常数先验未校准,不冒充置信度
                'model_type': 'fallback'
            }

    def predict_support_resistance(self, kdata: pd.DataFrame) -> Dict[str, Any]:
        """
        预测支撑阻力位

        Args:
            kdata: K线数据

        Returns:
            支撑阻力位预测结果
        """
        try:
            if not self._validate_kdata(kdata):
                raise ValueError('无效的K线数据')
            high_prices = kdata['high'].values
            low_prices = kdata['low'].values
            close_prices = kdata['close'].values

            # 使用分位数方法计算支撑阻力位
            resistance_levels = []
            support_levels = []

            # 多时间框架支撑阻力
            for window in [20, 50, 100]:
                if len(high_prices) >= window:
                    resistance_levels.append(np.percentile(high_prices[-window:], 95))
                    support_levels.append(np.percentile(low_prices[-window:], 5))

            # 斐波那契回撤位
            if len(high_prices) >= 50:
                recent_high = np.max(high_prices[-50:])
                recent_low = np.min(low_prices[-50:])
                fib_range = recent_high - recent_low

                fib_levels = {
                    '23.6%': recent_high - fib_range * 0.236,
                    '38.2%': recent_high - fib_range * 0.382,
                    '50.0%': recent_high - fib_range * 0.5,
                    '61.8%': recent_high - fib_range * 0.618,
                    '78.6%': recent_high - fib_range * 0.786
                }
            else:
                fib_levels = {}

            # 整数关口
            current_price = close_prices[-1]
            price_magnitude = 10 ** (len(str(int(current_price))) - 1)
            round_levels = [
                np.floor(current_price / price_magnitude) * price_magnitude,
                np.ceil(current_price / price_magnitude) * price_magnitude
            ]

            # 移动平均线作为动态支撑阻力
            ma_levels = {
                'MA5': kdata['close'].rolling(window=5).mean().iloc[-1],
                'MA10': kdata['close'].rolling(window=10).mean().iloc[-1],
                'MA20': kdata['close'].rolling(window=20).mean().iloc[-1],
                'MA50': kdata['close'].rolling(window=50).mean().iloc[-1] if len(kdata) >= 50 else None
            }

            # 筛选有效的支撑阻力位
            valid_resistance = [r for r in resistance_levels if r > current_price]
            valid_support = [s for s in support_levels if s < current_price]

            # 最近的支撑阻力位
            nearest_resistance = min(valid_resistance) if valid_resistance else None
            nearest_support = max(valid_support) if valid_support else None

            # 强度评估
            resistance_strength = len([r for r in resistance_levels if abs(r - nearest_resistance) < current_price * 0.01]) if nearest_resistance else 0
            support_strength = len([s for s in support_levels if abs(s - nearest_support) < current_price * 0.01]) if nearest_support else 0

            return {
                'nearest_resistance': float(nearest_resistance) if nearest_resistance else None,
                'nearest_support': float(nearest_support) if nearest_support else None,
                'resistance_strength': resistance_strength,
                'support_strength': support_strength,
                'all_resistance_levels': [float(r) for r in valid_resistance],
                'all_support_levels': [float(s) for s in valid_support],
                'fibonacci_levels': {k: float(v) for k, v in fib_levels.items()},
                'round_number_levels': [float(r) for r in round_levels],
                'moving_average_levels': {k: float(v) if v is not None else None for k, v in ma_levels.items()},
                'current_price': float(current_price),
                'confidence': None, 'score': None, 'confidence_calibrated': False,  # 常数先验未校准,不冒充置信度
                'model_type': 'technical_sr',
                'prediction_type': PredictionType.SUPPORT_RESISTANCE,
                'timestamp': datetime.now().isoformat()
            }

        except Exception as e:
            logger.error(f"支撑阻力位预测失败: {e}")
            return {
                'nearest_resistance': None,
                'nearest_support': None,
                'resistance_strength': 0,
                'support_strength': 0,
                'confidence': None, 'score': None, 'confidence_calibrated': False,  # 常数先验未校准,不冒充置信度
                'model_type': 'fallback'
            }

    def predict_volume_profile(self, kdata: pd.DataFrame) -> Dict[str, Any]:
        """
        预测成交量分布

        Args:
            kdata: K线数据

        Returns:
            成交量分布预测结果
        """
        try:
            if not self._validate_kdata(kdata):
                raise ValueError('无效的K线数据')
            if 'volume' not in kdata.columns:
                raise ValueError("缺少成交量数据")

            # 价格区间划分
            price_min = kdata['low'].min()
            price_max = kdata['high'].max()
            price_bins = np.linspace(price_min, price_max, 20)
            n_bins = len(price_bins) - 1

            # 计算每个价格区间的成交量 (向量化)
            n_samples = 10
            low_arr = kdata['low'].values
            high_arr = kdata['high'].values
            volume_arr = kdata['volume'].values

            t = np.linspace(0, 1, n_samples)
            price_samples = low_arr[:, np.newaxis] + t * (high_arr - low_arr)[:, np.newaxis]

            vol_per_sample = volume_arr[:, np.newaxis] / n_samples

            bin_indices = np.digitize(price_samples.ravel(), price_bins) - 1
            vol_flat = vol_per_sample.ravel()

            valid = (bin_indices >= 0) & (bin_indices < n_bins)

            volume_profile = np.bincount(
                bin_indices[valid],
                weights=vol_flat[valid],
                minlength=n_bins
            ).astype(float)

            # 找到成交量最大的价格区间（POC - Point of Control）
            poc_idx = np.argmax(volume_profile)
            poc_price = (price_bins[poc_idx] + price_bins[poc_idx + 1]) / 2

            # 计算价值区域（Value Area）- 包含70%成交量的价格区间
            total_volume = np.sum(volume_profile)
            target_volume = total_volume * 0.7

            # 从POC向两边扩展
            left_idx = right_idx = poc_idx
            accumulated_volume = volume_profile[poc_idx]

            while accumulated_volume < target_volume and (left_idx > 0 or right_idx < len(volume_profile) - 1):
                left_volume = volume_profile[left_idx - 1] if left_idx > 0 else 0
                right_volume = volume_profile[right_idx + 1] if right_idx < len(volume_profile) - 1 else 0

                if left_volume >= right_volume and left_idx > 0:
                    left_idx -= 1
                    accumulated_volume += volume_profile[left_idx]
                elif right_idx < len(volume_profile) - 1:
                    right_idx += 1
                    accumulated_volume += volume_profile[right_idx]
                else:
                    break

            value_area_high = (price_bins[right_idx] + price_bins[right_idx + 1]) / 2
            value_area_low = (price_bins[left_idx] + price_bins[left_idx + 1]) / 2

            # 成交量分布特征
            volume_distribution = {
                'price_levels': [(price_bins[i] + price_bins[i + 1]) / 2 for i in range(len(volume_profile))],
                'volume_amounts': volume_profile.tolist()
            }

            # 成交量集中度
            volume_concentration = np.max(volume_profile) / np.mean(volume_profile)

            # 当前价格相对位置
            current_price = kdata['close'].iloc[-1]
            if current_price > value_area_high:
                price_position = "价值区域上方"
            elif current_price < value_area_low:
                price_position = "价值区域下方"
            else:
                price_position = "价值区域内"

            return {
                'poc_price': float(poc_price),
                'value_area_high': float(value_area_high),
                'value_area_low': float(value_area_low),
                'volume_distribution': volume_distribution,
                'volume_concentration': float(volume_concentration),
                'current_price_position': price_position,
                'total_volume': float(total_volume),
                'confidence': None, 'score': None, 'confidence_calibrated': False,  # 常数先验未校准,不冒充置信度
                'model_type': 'volume_profile',
                'prediction_type': PredictionType.VOLUME_PROFILE,
                'timestamp': datetime.now().isoformat()
            }

        except Exception as e:
            logger.error(f"成交量分布预测失败: {e}")
            return {
                'poc_price': None,
                'value_area_high': None,
                'value_area_low': None,
                'volume_concentration': None,
                'degraded': True, 'status': 'error',
                'current_price_position': '未知',
                'confidence': None, 'score': None, 'confidence_calibrated': False,  # 常数先验未校准,不冒充置信度
                'model_type': 'fallback'
            }

    def predict_seasonality(self, kdata: pd.DataFrame) -> Dict[str, Any]:
        """
        预测季节性

        Args:
            kdata: K线数据（需要包含时间索引）

        Returns:
            季节性预测结果
        """
        try:
            if not self._validate_kdata(kdata):
                raise ValueError('无效的K线数据')
            # 确保有时间索引
            if not isinstance(kdata.index, pd.DatetimeIndex):
                if 'date' in kdata.columns:
                    kdata = kdata.set_index('date')
                else:
                    raise ValueError('季节性分析需要真实日期索引,不合成假日历')

            # 计算收益率
            returns = kdata['close'].pct_change().dropna()

            # 月度季节性
            monthly_returns = returns.groupby(returns.index.month).mean()
            best_month = monthly_returns.idxmax()
            worst_month = monthly_returns.idxmin()

            # 星期效应
            if len(returns) > 50:  # 确保有足够数据
                weekly_returns = returns.groupby(returns.index.dayofweek).mean()
                best_weekday = weekly_returns.idxmax()
                worst_weekday = weekly_returns.idxmin()

                weekday_names = ['周一', '周二', '周三', '周四', '周五', '周六', '周日']
                best_weekday_name = weekday_names[best_weekday]
                worst_weekday_name = weekday_names[worst_weekday]
            else:
                best_weekday_name = '数据不足'
                worst_weekday_name = '数据不足'
                weekly_returns = pd.Series()

            # 季度效应
            quarterly_returns = returns.groupby(returns.index.quarter).mean()
            best_quarter = quarterly_returns.idxmax() if len(quarterly_returns) > 0 else None
            worst_quarter = quarterly_returns.idxmin() if len(quarterly_returns) > 0 else 1

            # 年内时间效应（月份）
            month_names = ['1月', '2月', '3月', '4月', '5月', '6月',
                           '7月', '8月', '9月', '10月', '11月', '12月']
            best_month_name = month_names[best_month - 1] if len(monthly_returns) > 0 else '数据不足'
            worst_month_name = month_names[worst_month - 1] if len(monthly_returns) > 0 else '数据不足'

            # 季节性强度评估
            if len(monthly_returns) > 6:
                monthly_volatility = monthly_returns.std()
                seasonality_strength = monthly_volatility / abs(monthly_returns.mean()) if monthly_returns.mean() != 0 else 0
            else:
                seasonality_strength = 0

            # 当前时间的季节性预测
            current_date = kdata.index[-1] if len(kdata) > 0 else datetime.now()
            current_month = current_date.month
            current_weekday = current_date.weekday()
            current_quarter = (current_month - 1) // 3 + 1

            # 基于历史数据的当前时期预测
            current_month_return = monthly_returns.get(current_month, 0)
            current_quarter_return = quarterly_returns.get(current_quarter, 0)

            if len(weekly_returns) > current_weekday:
                current_weekday_return = weekly_returns.iloc[current_weekday]
            else:
                current_weekday_return = 0

            # 综合季节性评分
            seasonality_score = (
                current_month_return * 0.5 +
                current_quarter_return * 0.3 +
                current_weekday_return * 0.2
            )

            seasonality_outlook = "正面" if seasonality_score > 0.001 else "负面" if seasonality_score < -0.001 else "中性"

            return {
                'seasonality_outlook': seasonality_outlook,
                'seasonality_score': float(seasonality_score),
                'seasonality_strength': float(seasonality_strength),
                'best_month': best_month_name,
                'worst_month': worst_month_name,
                'best_weekday': best_weekday_name,
                'worst_weekday': worst_weekday_name,
                'best_quarter': f'第{best_quarter}季度' if best_quarter else None,
                'worst_quarter': f'第{worst_quarter}季度',
                'current_month_outlook': float(current_month_return),
                'current_weekday_outlook': float(current_weekday_return),
                'current_quarter_outlook': float(current_quarter_return),
                'confidence': None, 'score': None, 'confidence_calibrated': False,  # 常数先验未校准,不冒充置信度
                'model_type': 'seasonal_analysis',
                'prediction_type': PredictionType.SEASONALITY,
                'timestamp': datetime.now().isoformat()
            }

        except Exception as e:
            logger.error(f"季节性预测失败: {e}")
            return {
                'seasonality_outlook': '未知',
                'seasonality_score': None,
                'seasonality_strength': None,
                'degraded': True, 'status': 'error',
                'best_month': '未知',
                'worst_month': '未知',
                'confidence': None, 'score': None, 'confidence_calibrated': False,  # 常数先验未校准,不冒充置信度
                'model_type': 'fallback'
            }

    def optimize_parameters(self, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """
        优化参数（别名方法）

        Args:
            data: 包含current_config和historical_data的字典

        Returns:
            优化结果
        """
        return self.predict_parameter_optimization(data)

    def predict_risk_forecast(self, kdata: pd.DataFrame) -> Dict[str, Any]:
        """
        预测风险趋势

        Args:
            kdata: K线数据

        Returns:
            风险趋势预测结果
        """
        try:
            if len(kdata) < 20:
                return {
                    'status': 'error',
                    'message': '数据不足，需要至少20个数据点',
                    'risk_level': 'unknown',
                    'risk_score': None,  # 未评估不给中性分
                    'forecast_days': 0
                }

            _close = pd.to_numeric(kdata['close'], errors='coerce') if 'close' in kdata.columns else None
            if _close is None or _close.map(lambda x: isinstance(x,bool)).any() or not np.isfinite(_close).all() or (_close <= 0).any():
                return {'status': 'error', 'message': 'close含NaN/Inf/非正,风险未评估',
                        'risk_level': 'unknown', 'risk_score': None, 'assessed': False, 'forecast_days': 0}
            # 计算收益率
            returns = _close.pct_change().dropna()
            if len(returns) < 19 or not np.isfinite(returns).all():
                return {'status': 'error', 'message': '有效收益样本不足,风险未评估',
                        'risk_level': 'unknown', 'risk_score': None, 'assessed': False, 'forecast_days': 0}

            # 计算波动率（20日滚动）
            volatility = returns.rolling(window=20).std()
            current_volatility = volatility.iloc[-1] if len(volatility) > 0 else 0

            # 计算VaR (Value at Risk)
            var_95 = returns.quantile(0.05)  # 95% VaR
            var_99 = returns.quantile(0.01)  # 99% VaR

            # 计算最大回撤
            cumulative_returns = (1 + returns).cumprod()
            running_max = cumulative_returns.expanding().max()
            drawdown = (cumulative_returns - running_max) / running_max
            max_drawdown = drawdown.min()

            # 风险评分计算 (0-1, 1为最高风险)
            volatility_score = min(current_volatility * 10, 1.0)  # 标准化波动率
            var_score = min(abs(var_95) * 5, 1.0)  # VaR风险评分
            drawdown_score = min(abs(max_drawdown), 1.0)  # 回撤风险评分

            # 综合风险评分
            risk_score = (volatility_score * 0.4 + var_score * 0.4 + drawdown_score * 0.2)

            # 风险等级判断
            if risk_score < 0.3:
                risk_level = 'low'
                risk_description = '低风险'
            elif risk_score < 0.6:
                risk_level = 'medium'
                risk_description = '中等风险'
            elif risk_score < 0.8:
                risk_level = 'high'
                risk_description = '高风险'
            else:
                risk_level = 'extreme'
                risk_description = '极高风险'

            # 趋势预测（基于最近的波动率趋势）
            recent_volatility = volatility.tail(5).mean() if len(volatility) >= 5 else current_volatility
            volatility_trend = 'increasing' if current_volatility > recent_volatility else 'decreasing'

            return {
                'status': 'success',
                'risk_level': risk_level,
                'risk_description': risk_description,
                'risk_score': round(risk_score, 3),
                'current_volatility': round(current_volatility, 4),
                'var_95': round(var_95, 4),
                'var_99': round(var_99, 4),
                'max_drawdown': round(max_drawdown, 4),
                'volatility_trend': volatility_trend,
                'forecast_days': 5,
                'recommendations': self._get_risk_recommendations(risk_level, risk_score),
                'timestamp': datetime.now().isoformat()
            }

        except Exception as e:
            logger.error(f"风险趋势预测失败: {e}")
            return {
                'status': 'error',
                'message': f'预测失败: {str(e)}',
                'risk_level': 'unknown',
                'risk_score': None,  # 未评估不给中性分
                'forecast_days': 0
            }

    def _get_risk_recommendations(self, risk_level: str, risk_score: float) -> List[str]:
        """获取风险管理建议"""
        recommendations = []

        if risk_level == 'low':
            recommendations.extend([
                '当前风险较低，可适当增加仓位',
                '建议保持现有投资策略',
                '关注市场变化，准备风险管理措施'
            ])
        elif risk_level == 'medium':
            recommendations.extend([
                '风险适中，建议保持谨慎',
                '适当分散投资组合',
                '设置止损位，控制单笔损失'
            ])
        elif risk_level == 'high':
            recommendations.extend([
                '高风险警告，建议减少仓位',
                '加强风险监控，及时止损',
                '考虑对冲策略降低风险敞口'
            ])
        else:  # extreme
            recommendations.extend([
                '极高风险！建议立即减仓',
                '暂停新增投资，保护资本',
                '考虑清仓观望，等待风险降低'
            ])

        return recommendations

