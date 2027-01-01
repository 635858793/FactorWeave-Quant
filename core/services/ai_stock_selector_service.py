"""
ai_stock_selector_service.py
AI智能选股服务模块

用法示例：
    selector = AIStockSelector(model_type='ml')
    stock_df = ...  # 股票特征DataFrame
    criteria = {'industry': '科技', '市值_min': 100e8}
    selected = selector.select_stocks(stock_df, criteria)
    for code in selected:
        logger.info(f"{code selector.explain_selection(code}")
"""

from loguru import logger
from typing import List, Dict, Any, Optional
import pandas as pd
import numpy as np


class AIStockSelector:
    """
    智能选股主类，支持多因子、机器学习、深度学习等多种选股方式。

    参数:
        model_type: 选股模型类型（'ml', 'dl', 'factor'等）
        model_params: 模型参数字典
    """

    def __init__(self, model_type: str = 'ml', model_params: Dict[str, Any] = None):
        """
        初始化AI选股器
        :param model_type: 选股模型类型（'ml', 'dl', 'factor'等）
        :param model_params: 模型参数
        """
        self.model_type = model_type
        self.model_params = model_params or {}
        self.model = None
        self.feature_importance = None
        self.is_trained = False
        self.last_selection_error = None
        self.degraded = False
        self.degraded_reason = None
        
        # 初始化模型
        self._init_model()

    def _init_model(self):
        """初始化模型"""
        try:
            if self.model_type == 'ml':
                self._init_ml_model()
            elif self.model_type == 'dl':
                self._init_dl_model()
            elif self.model_type == 'factor':
                self.model = None
                logger.info("使用因子筛选模式")
            else:
                logger.warning(f"未知的模型类型: {self.model_type}，使用因子筛选模式")
                self.model = None
                self.degraded = True; self.degraded_reason = f'unknown_model_type:{self.model_type}'
        except Exception as e:
            logger.error(f"初始化模型失败: {e}")
            self.model = None
            self.degraded = True; self.degraded_reason = str(e)

    def _init_ml_model(self):
        """初始化机器学习模型"""
        try:
            from utils.imports import get_sklearn
            _sklearn_modules = get_sklearn()
            
            if not _sklearn_modules:
                logger.warning("sklearn 不可用，使用因子筛选模式")
                self.model = None
                self.degraded = True; self.degraded_reason = 'sklearn_unavailable'
                return
            
            sklearn_ensemble = _sklearn_modules.get('ensemble')
            if sklearn_ensemble:
                RandomForestClassifier = getattr(sklearn_ensemble, 'RandomForestClassifier', None)
                if RandomForestClassifier:
                    self.model = RandomForestClassifier(
                        n_estimators=self.model_params.get('n_estimators', 100),
                        max_depth=self.model_params.get('max_depth', None),
                        min_samples_split=self.model_params.get('min_samples_split', 5),
                        min_samples_leaf=self.model_params.get('min_samples_leaf', 2),
                        max_features=self.model_params.get('max_features', 'sqrt'),
                        bootstrap=True,
                        class_weight='balanced',
                        random_state=42
                    )
                    logger.info("机器学习模型初始化完成: RandomForestClassifier")
                    return
            
            logger.warning("无法初始化 RandomForestClassifier，使用因子筛选模式")
            self.model = None
            self.degraded = True; self.degraded_reason = 'model_unavailable_factor_fallback'
        except Exception as e:
            logger.error(f"初始化机器学习模型失败: {e}")
            self.model = None

    def _init_dl_model(self):
        """初始化深度学习模型"""
        try:
            import tensorflow as tf
            from tensorflow.keras.models import Sequential
            from tensorflow.keras.layers import Dense, Dropout, BatchNormalization
            from tensorflow.keras.optimizers import Adam
            from tensorflow.keras.callbacks import EarlyStopping, ReduceLROnPlateau
            
            # 创建模型
            model = Sequential()
            
            # 输入层
            input_dim = self.model_params.get('input_dim', 10)
            model.add(Dense(128, input_dim=input_dim, activation='relu'))
            model.add(BatchNormalization())
            model.add(Dropout(0.3))
            
            # 隐藏层1
            model.add(Dense(64, activation='relu'))
            model.add(BatchNormalization())
            model.add(Dropout(0.3))
            
            # 隐藏层2
            model.add(Dense(32, activation='relu'))
            model.add(BatchNormalization())
            model.add(Dropout(0.2))
            
            # 输出层（二分类：买入/不买入）
            model.add(Dense(1, activation='sigmoid'))
            
            # 编译模型
            model.compile(
                optimizer=Adam(learning_rate=self.model_params.get('learning_rate', 0.001)),
                loss='binary_crossentropy',
                metrics=['accuracy']
            )
            
            self.model = model
            logger.info("深度学习模型初始化完成: Neural Network")
            
        except ImportError:
            logger.warning("TensorFlow 未安装，使用因子筛选模式")
            self.model = None
            self.degraded = True; self.degraded_reason = 'tensorflow_unavailable'
        except Exception as e:
            logger.error(f"初始化深度学习模型失败: {e}")
            self.model = None

    @staticmethod
    def _positive_class_index(classes):
        """正类列定位,口径同 core/signal/enhanced.py:True/数值1/
        buy/long/positive/up;无正类返回 None。"""
        for _i, _c in enumerate(classes):
            _cn = _c.item() if hasattr(_c, 'item') else _c
            if _cn is True or (isinstance(_cn, (int, float))
                    and not isinstance(_cn, bool) and _cn == 1) \
                    or (isinstance(_cn, str)
                        and _cn.strip().lower() in ('buy', 'long', 'positive', 'up')):
                return _i
        return None

    def _reject_training(self, reason: str):
        self.is_trained = False
        self.degraded = True
        self.degraded_reason = reason
        logger.error(f"拒绝训练(标签退化,不得报已训练): {reason}")

    def train_model(self, X_train: pd.DataFrame, y_train: pd.Series):
        """
        训练模型
        
        Args:
            X_train: 训练特征数据
            y_train: 训练标签数据
        """
        try:
            if self.model is None:
                logger.warning("模型未初始化，无法训练")
                return
            
            if self.model_type == 'ml':
                # 单类/无正类标签训练出的模型 predict_proba 只有负类列,
                # 此前被当买入概率全 1.0;拒绝训练,不报 is_trained。
                _labels = list(pd.unique(pd.Series(y_train).dropna()))
                if len(_labels) < 2:
                    self._reject_training(f'single_class_labels:{_labels!r}')
                    return
                if self._positive_class_index(_labels) is None:
                    self._reject_training(f'positive_class_missing:{_labels!r}')
                    return
                self.model.fit(X_train, y_train)
                _raw_classes = getattr(self.model, 'classes_', None)
                _classes = list(_raw_classes) if _raw_classes is not None else []
                if len(_classes) < 2 or self._positive_class_index(_classes) is None:
                    self._reject_training(f'ml_classes_invalid:{_classes!r}')
                    return
                self.is_trained = True
                
                # 提取特征重要性
                if hasattr(self.model, 'feature_importances_'):
                    self.feature_importance = self.model.feature_importances_
                
                logger.info("机器学习模型训练完成")
                
            elif self.model_type == 'dl':
                _labels = list(pd.unique(pd.Series(y_train).dropna()))
                if len(_labels) < 2:
                    self._reject_training(f'single_class_labels:{_labels!r}')
                    return
                from tensorflow.keras.callbacks import EarlyStopping, ReduceLROnPlateau
                # 定义回调函数
                early_stopping = EarlyStopping(
                    monitor='val_loss',
                    patience=10,
                    restore_best_weights=True
                )
                
                reduce_lr = ReduceLROnPlateau(
                    monitor='val_loss',
                    factor=0.2,
                    patience=5,
                    min_lr=1e-6
                )
                
                # 训练模型
                history = self.model.fit(
                    X_train, y_train,
                    epochs=self.model_params.get('epochs', 100),
                    batch_size=self.model_params.get('batch_size', 32),
                    validation_split=0.2,
                    callbacks=[early_stopping, reduce_lr],
                    verbose=0,
                    shuffle=True
                )
                
                self.is_trained = True
                logger.info("深度学习模型训练完成")
                
            else:
                logger.warning(f"模型类型 {self.model_type} 不需要训练")
                
        except Exception as e:
            logger.error(f"模型训练失败: {e}")
            self.is_trained = False
            self.degraded = True
            self.degraded_reason = f'train_failed:{e}'

    def predict(self, X: pd.DataFrame) -> np.ndarray:
        """
        使用模型进行预测
        
        Args:
            X: 特征数据
            
        Returns:
            预测结果（概率或类别）
        """
        try:
            if self.model is None or not self.is_trained:
                raise RuntimeError("模型未训练, 拒绝预测(fail-closed)")
            
            if self.model_type == 'ml':
                # 按 classes_ 定位正类列(口径同 core/signal/enhanced.py):
                # 单类/无正类时第 0/1 列语义任意,负类概率不得当买入概率。
                proba = np.asarray(self.model.predict_proba(X), dtype=float)
                if proba.ndim != 2 or proba.shape[1] < 2:
                    self.degraded = True
                    self.degraded_reason = 'ml_proba_shape_invalid'
                    raise RuntimeError(
                        f"模型概率形状异常(单类模型拒绝预测): {proba.shape}")
                if len(X) != proba.shape[0]:
                    self.degraded = True
                    self.degraded_reason = 'ml_proba_length_mismatch'
                    raise RuntimeError("模型概率行数与输入不一致")
                _raw_classes = getattr(self.model, 'classes_', None)
                _classes = list(_raw_classes) if _raw_classes is not None else []
                if len(_classes) != proba.shape[1] \
                        or len(set(map(repr, _classes))) != len(_classes):
                    self.degraded = True
                    self.degraded_reason = 'ml_classes_mismatch'
                    raise RuntimeError(
                        f"模型 classes_ 与概率列数不一致: {_classes!r}")
                if not np.isfinite(proba).all() or (proba < 0).any() \
                        or (proba > 1).any() \
                        or not np.allclose(proba.sum(axis=1), 1.0, atol=1e-3):
                    self.degraded = True
                    self.degraded_reason = 'ml_proba_not_distribution'
                    raise RuntimeError("模型概率不是合法分布")
                _pos = self._positive_class_index(_classes)
                if _pos is None:
                    self.degraded = True
                    self.degraded_reason = f'ml_positive_class_missing:{_classes!r}'
                    raise RuntimeError(
                        f"模型无正类,拒绝把负类概率当买入概率: {_classes!r}")
                return proba[:, _pos]

            elif self.model_type == 'dl':
                # sigmoid 单输出即买入概率;形状/范围异常拒绝冒充概率
                proba = np.asarray(self.model.predict(X, verbose=0), dtype=float)
                if proba.ndim == 2 and proba.shape[1] == 1:
                    proba = proba[:, 0]
                if proba.ndim != 1 or len(proba) != len(X) \
                        or not np.isfinite(proba).all() \
                        or (proba < 0).any() or (proba > 1).any():
                    self.degraded = True
                    self.degraded_reason = 'dl_proba_invalid'
                    raise RuntimeError(f"DL 模型概率异常: shape={proba.shape}")
                return proba
                
            else:
                raise RuntimeError(f"模型类型 {self.model_type} 不支持预测")
                
        except Exception as e:
            logger.error(f"预测失败: {e}")
            raise

    def select_stocks(self, stock_data: pd.DataFrame, criteria: Dict[str, Any]) -> List[str]:
        """
        根据输入数据和选股条件，返回推荐股票列表
        :param stock_data: 股票特征数据（DataFrame，需包含code列）
        :param criteria: 选股条件（如行业、市值、因子阈值等）
        :return: 推荐股票代码列表
        """
        if not isinstance(criteria, dict):
            raise ValueError('criteria须dict')
        df = self._kdata_preprocess(stock_data, context="AI选股")
        if df is None or df.empty:
            self.last_selection_error = 'empty_input'
            return []
        self.last_selection_error = None
        # 身份门:code列必填、逐行非空字符串、不得重复(坏身份原样返回=串号/500)
        if 'code' not in df.columns:
            self.last_selection_error = 'code_column_missing'
            raise ValueError('选股数据缺code列拒绝假空选股')
        _codes = df['code'].tolist()
        if any(not isinstance(c, str) or not c.strip() for c in _codes):
            self.last_selection_error = 'code_invalid'
            raise ValueError('code须逐行非空字符串')
        if len(set(_codes)) != len(_codes):
            self.last_selection_error = 'code_duplicated'
            raise ValueError('code重复拒绝选股')
        for _ck, _cv in criteria.items():
            if _ck != 'industry' and (isinstance(_cv, bool)
                    or not isinstance(_cv, (int, float))
                    or _cv != _cv or abs(_cv) == float('inf')):
                raise ValueError(f'criteria.{_ck}须有限数值')
        _known={'industry','市值_min','市值_max','pe_min','pe_max','pb_min','pb_max','roe_min','roe_max','threshold'}
        _unknown=set(criteria or {})-_known
        if _unknown:
            self.last_selection_error=f'unknown_criteria:{sorted(_unknown)}'
            raise ValueError(f"未知选股条件不得静默忽略: {sorted(_unknown)}")
        if 'threshold' in criteria and not (self.model is not None and self.is_trained):
            # threshold仅训练模型路径生效,未训练时静默忽略=假过滤
            self.last_selection_error = 'threshold_requires_trained_model'
            raise ValueError('threshold条件在未训练模型下不生效,拒绝静默忽略')
        if self.model_type in ('ml','dl') and (self.model is None or not self.is_trained):
            self.degraded=True
            self.degraded_reason=self.degraded_reason or 'model_untrained_factor_fallback'
            logger.warning(f"模型未训练/不可用,降级因子筛选(degraded): {self.degraded_reason}")
        # 指定筛选列缺失不得静默跳过冒充已过滤
        _filters = [('industry','industry','eq'), ('市值_min','market_cap','ge'),
                    ('市值_max','market_cap','le'), ('pe_min','pe','ge'),
                    ('pe_max','pe','le'), ('pb_min','pb','ge'),
                    ('pb_max','pb','le'), ('roe_min','roe','ge'),
                    ('roe_max','roe','le')]
        for _crit, _col, _op in _filters:
            if _crit not in criteria or criteria[_crit] in (None, ''):
                continue
            if _col not in df.columns:
                self.last_selection_error = f'missing_filter_column:{_col}'
                raise ValueError(f"选股条件 {_crit} 需要列 {_col},数据缺失拒绝假过滤")
            _vals = df[_col] if _op == 'eq' else pd.to_numeric(df[_col], errors='coerce')
            if _op == 'eq': df = df[_vals == criteria[_crit]]
            elif _op == 'ge': df = df[_vals >= criteria[_crit]]
            else: df = df[_vals <= criteria[_crit]]
        if self.model is not None and self.is_trained:
            try:
                feature_columns = [c for c in df.select_dtypes(include='number').columns
                                   if c not in ('code',)]
                if not feature_columns:
                    raise RuntimeError("无数值特征列,模型预测不可用")
                X = df[feature_columns]
                if X.isna().any().any() or not np.isfinite(X.to_numpy(dtype=float)).all():
                    raise RuntimeError("特征含缺失/Inf,拒绝填0冒充完整特征预测")
                proba = np.asarray(self.predict(X), dtype=float)
                if len(proba) != len(df) or not np.isfinite(proba).all():
                    raise RuntimeError("模型预测长度/有限性异常")
                df = df.copy(); df['prediction'] = proba
                df = df[df['prediction'] >= criteria.get('threshold', 0.5)]
            except Exception as e:
                # 模型失败不得返规则结果冒充模型选股
                self.last_selection_error = str(e)
                raise RuntimeError(f"模型选股失败: {e}") from e
        return df['code'].tolist() if 'code' in df.columns else []

    def explain_selection(
        self,
        stock_code: str,
        stock_data: Optional[pd.DataFrame] = None,
        method: str = "feature_importance"
    ) -> str:
        """
        返回指定股票的AI选股理由/因子解释
        :param stock_code: 股票代码
        :param stock_data: 股票特征数据（可选）
        :param method: 解释方法（feature_importance, shap, lime）
        :return: 解释说明
        """
        try:
            if self.model_type == 'factor':
                return "因子筛选模式:按给定筛选条件过滤(无模型解释)"
            
            elif self.model_type == 'ml' and self.is_trained:
                # 尝试使用高级可解释性工具
                try:
                    from .model_explainer import ModelExplainer, ExplainabilityMethod
                    
                    if stock_data is not None and not stock_data.empty:
                        # 提取特征列
                        feature_columns = [col for col in stock_data.columns if col not in ['code', 'name', 'industry']]
                        
                        if feature_columns and self.model is not None:
                            # 创建解释器
                            explainer = ModelExplainer(self.model, feature_columns)
                            
                            # 获取股票特征
                            stock_row = stock_data[stock_data['code'] == stock_code]
                            if not stock_row.empty:
                                instance = stock_row[feature_columns].iloc[0]
                                
                                # 根据方法选择解释方式
                                if method == "shap":
                                    from .model_explainer import ExplainabilityMethod
                                    explanation = explainer.explain_with_shap(stock_data[feature_columns])
                                elif method == "lime":
                                    explanation = explainer.explain_with_lime(stock_data[feature_columns], instance)
                                else:
                                    explanation = explainer.explain_with_feature_importance(stock_data[feature_columns])
                                
                                # 生成解释文本
                                return self._format_explanation(explanation, stock_code, instance)
                
                except Exception as e:
                    logger.warning(f"高级可解释性工具失败，使用基础解释: {e}")
                
                # 回退到基础解释
                if self.feature_importance is not None:
                    explanation = f"基于机器学习模型（{type(self.model).__name__}）的选股分析：\n"
                    
                    if stock_data is not None and not stock_data.empty:
                        stock_row = stock_data[stock_data['code'] == stock_code]
                        if not stock_row.empty:
                            feature_columns = [col for col in stock_data.columns if col not in ['code', 'name', 'industry']]
                            if feature_columns:
                                feature_values = stock_row[feature_columns].iloc[0]
                                
                                importance_dict = dict(zip(feature_columns, self.feature_importance))
                                sorted_features = sorted(importance_dict.items(), key=lambda x: x[1], reverse=True)
                                
                                explanation += "\n关键特征贡献：\n"
                                for feature, importance in sorted_features[:5]:
                                    value = feature_values.get(feature, 0)
                                    explanation += f"- {feature}: {value:.2f} (重要性: {importance:.3f})\n"
                    
                    return explanation
            
            elif self.model_type == 'dl' and self.is_trained:
                return "基于深度学习模型的选股分析：模型通过多层神经网络学习股票特征，预测该股票具有投资价值"
            
            else:
                return f"模型未训练/不可用,无模型解释(degraded={getattr(self,'degraded',True)}:{getattr(self,'degraded_reason',None)})"
        except Exception as e:
            logger.error(f"生成选股解释失败: {e}")
            return f"解释生成失败,无可用解释: {e}"
    
    def _format_explanation(
        self,
        explanation: Any,
        stock_code: str,
        instance: pd.Series
    ) -> str:
        """格式化解释结果
        
        Args:
            explanation: 模型解释结果
            stock_code: 股票代码
            instance: 股票特征
            
        Returns:
            格式化的解释文本
        """
        try:
            result = f"股票 {stock_code} 的选股分析：\n\n"
            result += f"解释方法: {explanation.method}\n"
            result += f"摘要: {explanation.summary}\n\n"
            
            if explanation.feature_explanations:
                result += "关键特征贡献：\n"
                for feat_exp in explanation.feature_explanations[:10]:
                    direction_text = "正向" if feat_exp.direction == "positive" else "负向"
                    result += f"- {feat_exp.feature_name}: {feat_exp.contribution:.4f} ({direction_text})\n"
            
            return result
            
        except Exception as e:
            logger.warning(f"格式化解释失败: {e}")
            return f"股票 {stock_code} 解释格式化失败,无可用解释"

    def _kdata_preprocess(self, df: pd.DataFrame, context="分析") -> pd.DataFrame:
        """K线数据预处理"""
        try:
            from utils.data_preprocessing import kdata_preprocess
            return kdata_preprocess(df, context)
        except ImportError:
            # 如果导入失败，返回原数据
            logger.info(f" 无法导入统一的数据预处理模块，使用原数据")
            return df
        except Exception as e:
            logger.info(f"[ERROR] 数据预处理失败: {str(e)}")
            return df

# 后续可扩展：模型训练、自动调参、批量选股等