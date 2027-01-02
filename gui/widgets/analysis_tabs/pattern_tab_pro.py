"""
专业级形态分析标签页 - 对标行业专业软件
"""
import json
from PyQt5.QtCore import pyqtSignal
from PyQt5.QtCore import QThread
from loguru import logger
import numpy as np
import pandas as pd
import traceback
import time
from typing import Dict, Any, List, Optional, Tuple
from datetime import datetime, timedelta
from PyQt5.QtWidgets import *
from PyQt5.QtCore import *
from PyQt5.QtGui import *

from analysis.pattern_recognition import EnhancedPatternRecognizer
from db.models.ai_config_models import get_ai_config_manager
from .base_tab import BaseAnalysisTab
from core.events.types import PatternSignalsDisplayEvent
from analysis.pattern_manager import PatternManager
from gui.widgets.chart_mixins.signal_mixin import PatternStyleManager
from core.services.backtest_result_manager import BacktestResultManager, BacktestResult
from core.utils.user_error import show_user_error

logger = logger

def _pattern_score(d):
    """形态未校准评分: score优先;bool/NaN/Inf/越界0..1按0未评估,不生成信号。"""
    import math as _m
    def _ok(v):
        return isinstance(v,(int,float)) and not isinstance(v,bool) and _m.isfinite(v) and 0 <= v <= 1
    if not isinstance(d, dict):
        v = getattr(d, 'score', None)
        return float(v) if _ok(v) else 0.0
    for k in ('score', 'confidence'):
        v = d.get(k)
        if _ok(v):
            return float(v)
        if v is not None:
            return 0.0
    return 0.0



def _kdata_real_data(kdata):
    """real_data 按 K线 attrs 来源标记(iter221B):显式真实且无
    simulated/degraded/error 才 True,无标记=未知 False,不硬编码。"""
    _attrs = getattr(kdata, 'attrs', None) or {}
    if not isinstance(_attrs, dict):
        return False, 'unknown'
    if _attrs.get('error') or _attrs.get('errors'):
        return False, 'kdata_error'
    from core.bool_parsing import strict_bool as _sb221
    if _sb221(_attrs.get('is_simulated')) or _sb221(_attrs.get('simulated')) \
            or _sb221(_attrs.get('degraded')) or _sb221(_attrs.get('partial')):
        return False, 'kdata_degraded_or_simulated'
    if _attrs.get('is_real') is True or _attrs.get('real_data') is True:
        return True, 'kdata_attrs'
    if str(_attrs.get('data_quality', '')).strip().lower() in ('real', 'real_data'):
        return True, 'kdata_attrs'
    return False, 'unknown'


def _pattern_error_result(msg):
    """异常哨兵:与真无形态 [] 不同形,调用方须披露 error。"""
    return [{'error': str(msg), 'degraded': True, 'real_data': False}]


def _is_pattern_error(patterns):
    return (isinstance(patterns, list) and len(patterns) == 1
            and isinstance(patterns[0], dict)
            and bool(patterns[0].get('error')))


class AnalysisThread(QThread):
    """高性能分析线程 - 异步执行形态识别"""

    progress_updated = pyqtSignal(int, str)  # 进度更新信号
    analysis_completed = pyqtSignal(dict)    # 分析完成信号
    error_occurred = pyqtSignal(str)         # 错误发生信号
    pattern_stats_ready = pyqtSignal(list, object)  # 形态统计数据就绪信号（线程安全）

    def __init__(self, kdata, sensitivity=0.7, enable_ml=True, enable_alerts=True,
                 enable_historical=False, config_manager=None, filters=None, selected_patterns=None,
                 ai_prediction_service=None, prediction_days=5, pattern_tab=None):
        super().__init__()
        self.kdata = kdata
        self.current_kdata = kdata  # 添加current_kdata别名
        self.pattern_tab = pattern_tab  # 存储pattern_tab引用
        self.sensitivity = sensitivity
        logger.info(f"[AnalysisThread] 初始化: sensitivity={self.sensitivity}")
        self.enable_ml = enable_ml
        self.enable_alerts = enable_alerts
        self.enable_historical = enable_historical
        self.config_manager = config_manager
        self.filters = filters if filters is not None else {}
        self.selected_patterns = selected_patterns if selected_patterns is not None else []
        logger.info(f"AnalysisThread: 接收到的 selected_patterns = {self.selected_patterns}")
        self.ai_prediction_service = ai_prediction_service  # 添加AI预测服务
        self.prediction_days = prediction_days  # 添加预测天数
        self.is_cancelled = False  # 添加取消标志
        logger.debug(f"AnalysisThread: 线程已初始化，接收到 {len(self.selected_patterns)} 个待识别形态")

    def cancel(self):
        """取消分析任务"""
        self.is_cancelled = True
        logger.info("[AnalysisThread] 收到取消请求")

    def run(self):
        """执行分析任务"""
        try:
            if self.kdata is None or len(self.kdata) < 20:  # 至少需要20个数据点
                logger.warning(f"K线数据不足，数据点: {len(self.kdata) if self.kdata is not None else 'None'}")
                self.error_occurred.emit("K线数据不足，无法分析")
                return

            if self.is_cancelled:
                logger.info("[AnalysisThread] 任务已取消，退出分析")
                return

            logger.info(f"开始分析，K线数据长度: {len(self.kdata)}, 时间范围: {self.kdata.index[0]} - {self.kdata.index[-1]}")

            results = {
                'patterns': [],
                'predictions': {},
                'statistics': {},
                'alerts': []
            }

            # 步骤1: 形态识别 (40%)
            self.progress_updated.emit(10, "正在识别形态...")
            patterns = self._detect_patterns()
            logger.debug(f"形态识别完成，返回 {len(patterns)} 个原始形态")

            if self.is_cancelled:
                logger.info("[AnalysisThread] 任务已取消，跳过后续处理")
                return

            # 应用筛选
            filtered_patterns = self._filter_patterns(patterns)

            # 通过信号通知主线程处理历史统计数据（线程安全）
            if filtered_patterns:
                self.pattern_stats_ready.emit(filtered_patterns, self.kdata)

            results['patterns'] = filtered_patterns
            logger.info(f"形态识别完成，识别到 {len(patterns)} 个形态, 筛选后剩余 {len(filtered_patterns)} 个")
            self.progress_updated.emit(40, f"识别到 {len(filtered_patterns)} 个形态")

            if self.is_cancelled:
                logger.info("[AnalysisThread] 任务已取消，跳过AI预测")
                return

            # 步骤2: 机器学习预测 (30%)
            if self.enable_ml and filtered_patterns:
                self.progress_updated.emit(50, "正在进行AI预测...")
                predictions = self._generate_ml_predictions(filtered_patterns)
                results['predictions'] = predictions
                self.progress_updated.emit(70, "AI预测完成")

            if self.is_cancelled:
                logger.info("[AnalysisThread] 任务已取消，跳过统计分析")
                return

            # 步骤3: 统计分析 (20%)
            if filtered_patterns:
                self.progress_updated.emit(75, "正在计算统计数据...")
                statistics = self._calculate_statistics(filtered_patterns)
                results['statistics'] = statistics
                self.progress_updated.emit(90, "统计分析完成")

            if self.is_cancelled:
                logger.info("[AnalysisThread] 任务已取消，跳过预警生成")
                return

            # 步骤4: 生成预警 (8%)
            if self.enable_alerts and filtered_patterns:
                self.progress_updated.emit(85, "正在生成预警...")
                alerts = self._generate_alerts(filtered_patterns)
                results['alerts'] = alerts
                self.progress_updated.emit(90, "预警生成完成")

            if self.is_cancelled:
                logger.info("[AnalysisThread] 任务已取消，跳过历史分析")
                return

            # 步骤5: 历史分析 (10%)
            if self.enable_historical and filtered_patterns:
                self.progress_updated.emit(95, "执行历史分析...")
                historical_data = self._perform_historical_analysis(filtered_patterns)
                results['historical_analysis'] = historical_data

            if self.is_cancelled:
                logger.info("[AnalysisThread] 任务已取消，不发送结果")
                return

            self.progress_updated.emit(100, "分析完成")
            logger.debug(f"准备发射analysis_completed信号，结果: {list(results.keys())}")
            self.analysis_completed.emit(results)
            logger.debug("analysis_completed信号已发射")

        except Exception as e:
            if getattr(self, 'is_cancelled', False):
                return
            error_msg = f"分析过程中发生错误: {str(e)}"
            logger.error(error_msg)
            logger.error(f"错误详情: {traceback.format_exc()}")
            self.error_occurred.emit(error_msg)
            # 确保信号被发射
            import time
            time.sleep(0.1)

    def _filter_patterns(self, patterns: List[Dict]) -> List[Dict]:
        """根据UI标准筛选形态"""
        if not self.filters:
            return patterns

        min_conf = self.filters.get('min_confidence', 0.0)
        max_conf = self.filters.get('max_confidence', 1.0)
        min_succ = self.filters.get('min_success_rate', 0.0)
        max_succ = self.filters.get('max_success_rate', 1.0)
        risk_level = self.filters.get('risk_level', '全部')

        # 浮点数比较的容差
        epsilon = 1e-9

        filtered_list = []
        for p in patterns:
            # 置信度检查
            confidence = _pattern_score(p)
            if not (confidence >= min_conf - epsilon and confidence <= max_conf + epsilon):
                logger.debug(f"过滤掉形态 '{p.get('pattern_name', 'N/A')}': "
                      f"置信度 {confidence:.2f} 不在 [{min_conf:.2f}, {max_conf:.2f}] 范围内。")
                continue

            # 成功率检查 (R252-G1: success_rate 缺失时宽容处理，仅按置信度过滤)
            success_rate = p.get('success_rate')
            if success_rate is None:
                logger.debug(f"形态 '{p.get('pattern_name', 'N/A')}' 缺少成功率字段，跳过成功率过滤。")
            elif not (success_rate >= min_succ - epsilon and success_rate <= max_succ + epsilon):
                logger.debug(f"过滤掉形态 '{p.get('pattern_name', 'N/A')}': "
                      f"成功率 {success_rate:.2f} 不在 [{min_succ:.2f}, {max_succ:.2f}] 范围内。")
                continue

            # 风险等级检查
            if risk_level != '全部':
                risk_map = {'低风险': 'low', '中风险': 'medium', '高风险': 'high'}
                expected_risk = risk_map.get(risk_level)
                pattern_risk = str(p.get('risk_level', '')).lower()
                if expected_risk and pattern_risk != expected_risk:
                    logger.debug(f"过滤掉形态 '{p.get('pattern_name', 'N/A')}': "
                          f"风险等级 '{pattern_risk}' 不匹配筛选条件 '{expected_risk}'。")
                    continue

            filtered_list.append(p)

        return filtered_list

    def _detect_patterns(self) -> List[Dict]:
        """检测形态 - 一键分析版本（快速扫描）"""
        try:
            # 导入形态识别器
            from analysis.pattern_recognition import EnhancedPatternRecognizer

            # 使用增强的形态识别器
            recognizer = EnhancedPatternRecognizer(debug_mode=True)

            logger.debug(f"一键分析模式：即将调用identify_patterns，识别列表: {self.selected_patterns}")

            #  一键分析特点：
            # 1. 只识别用户选择的形态类型
            # 2. 使用较高的评分阈值，确保结果质量
            # 3. 数据采样优化，提升分析速度

            # 数据采样：根据K线总长度动态调整采样范围（优化阈值）
            total_len = len(self.kdata)
            if total_len <= 100:
                sample_ratio = 1.0
            elif total_len <= 300:
                sample_ratio = 0.8
            elif total_len <= 500:
                sample_ratio = 0.7
            elif total_len <= 1000:
                sample_ratio = 0.5
            else:
                sample_ratio = 0.4
            
            sample_size = max(100, int(total_len * sample_ratio))
            kdata_sample = self.kdata.tail(sample_size)
            sample_offset = total_len - len(kdata_sample)  # 计算采样起始偏移量
            logger.debug(f"使用最近 {len(kdata_sample)} / {total_len} 根K线 ({sample_ratio*100:.0f}%)，偏移量={sample_offset}")

            # 执行形态识别
            # 使用线程启动时传入的 confidence_threshold 参数
            sensitivity = self.sensitivity
            slider_value = int(sensitivity * 100)
            # 使用传入的min_confidence作为阈值（通过sensitivity传递）
            threshold = sensitivity  # 此时sensitivity实际是confidence_threshold值
            logger.info(f"开始形态识别，滑块值={slider_value}%, sensitivity={sensitivity:.0%}, threshold={threshold:.0%}")
            patterns = recognizer.identify_patterns(
                kdata_sample,
                confidence_threshold=threshold,
                pattern_types=self.selected_patterns
            )
            logger.info(f"原始识别结果: {len(patterns)} 个形态")
            if len(patterns) == 0:
                logger.warning("[DEBUG] 没有识别到形态，请检查算法和参数")

            # 转换为字典格式并进行数据清理
            pattern_dicts = []

            for pattern in patterns:
                # 如果是PatternResult对象，转为字典
                if hasattr(pattern, 'to_dict'):
                    pattern_dict = pattern.to_dict()
                else:
                    # 已经是字典，直接使用
                    pattern_dict = pattern

                # 添加一键分析标识
                pattern_dict['analysis_type'] = 'one_click'
                pattern_dict['scan_mode'] = 'quick'

                # 索引偏移补偿：将采样数据的索引转换为原始数据的索引
                if sample_offset > 0 and 'start_index' in pattern_dict and pattern_dict['start_index'] is not None:
                    pattern_dict['start_index'] = pattern_dict['start_index'] + sample_offset
                if sample_offset > 0 and 'end_index' in pattern_dict and pattern_dict['end_index'] is not None:
                    pattern_dict['end_index'] = pattern_dict['end_index'] + sample_offset
                if sample_offset > 0 and 'index' in pattern_dict and pattern_dict['index'] is not None:
                    pattern_dict['index'] = pattern_dict['index'] + sample_offset

                # 数据校验和清洗
                self._validate_and_clean_pattern(pattern_dict)

                # R252-G1: 兜底 success_rate / risk_level
                # (PatternResult.to_dict() 不产出成功率字段，缺失时统一补默认值)
                if pattern_dict.get('success_rate') is None:
                    pattern_dict['success_rate_source'] = 'no_data'  # 缺失保持None，不补0.7编造
                if not pattern_dict.get('risk_level'):
                    pattern_dict['risk_level'] = None  # iter178 缺失未评估不编medium
                    pattern_dict['risk_level_source'] = 'no_data'

                # 添加目标价和建议字段
                pattern_name = pattern_dict.get('pattern_name', '')
                confidence = _pattern_score(pattern_dict)
                price = pattern_dict.get('price', 0.0)
                
                # 计算目标价
                if price and isinstance(price, (int, float)) and price > 0:
                    signal = pattern_dict.get('signal', 'neutral')
                    if signal == 'buy' or signal == 'bullish':
                        target_price = price * 1.05
                    elif signal == 'sell' or signal == 'bearish':
                        target_price = price * 0.95
                    else:
                        target_price = price
                    pattern_dict['target_price'] = f"{target_price:.2f}"
                else:
                    pattern_dict['target_price'] = "N/A"
                
                # 添加建议
                if confidence > 0.8:
                    if '顶' in pattern_name or '上吊' in pattern_name:
                        pattern_dict['recommendation'] = "强烈建议卖出"
                    elif '底' in pattern_name or '锤子' in pattern_name:
                        pattern_dict['recommendation'] = "强烈建议买入"
                    else:
                        pattern_dict['recommendation'] = "密切关注"
                elif confidence > 0.6:
                    pattern_dict['recommendation'] = "谨慎操作"
                else:
                    pattern_dict['recommendation'] = "继续观察"
                
                pattern_dicts.append(pattern_dict)

            # 转换成列表，并按置信度排序
            pattern_dicts.sort(key=lambda x: _pattern_score(x), reverse=True)

            logger.info(f"快速扫描完成，检测到 {len(pattern_dicts)} 个形态")
            return pattern_dicts

        except Exception as e:
            logger.error(f"形态识别出错: {e}")
            logger.error(f"错误详情: {traceback.format_exc()}")
            return []

    def _validate_and_clean_pattern(self, pattern: Dict) -> None:
        """验证并清理形态数据（性能优化版）"""
        # 确保基本字段存在
        required_fields = {
            'pattern_name': '未知形态',
            'type': pattern.get('pattern_name', '未知形态'),
            'signal': 'neutral',
            'confidence': 0.0,  # 缺失不补0.5
            'index': 0,
            'price': 0.0
        }

        for field, default_value in required_fields.items():
            if field not in pattern or pattern[field] is None:
                pattern[field] = default_value

        # 确保索引字段存在
        if 'start_index' not in pattern or pattern.get('start_index') is None:
            pattern['start_index'] = pattern.get('index', 0)
        if 'end_index' not in pattern or pattern.get('end_index') is None:
            pattern['end_index'] = pattern.get('index', 0)

        # 检查和修正置信度
        import math as _m
        if isinstance(pattern['confidence'], bool) or not isinstance(pattern['confidence'], (int, float)) or not _m.isfinite(pattern['confidence']):
            pattern['confidence'] = 0; pattern['confidence_degraded']=True
        elif pattern['confidence'] < 0 or pattern['confidence'] > 1:
            pattern['confidence'] = max(0, min(pattern['confidence'], 1))

        # 成功率延迟到批量处理，不再在单个形态验证中查询
        # 使用预设默认值（如果已有值则保留，用于一键分析场景）
        if 'success_rate' not in pattern or pattern.get('success_rate') is None:
            pattern['success_rate'] = None  # 无历史实测不补默认值编造
        pattern['success_rate_source'] = pattern.get('success_rate_source') or 'no_data'

        if 'risk_level' not in pattern or pattern.get('risk_level') is None:
            pattern['risk_level'] = None
            pattern['risk_level_source'] = 'no_data'

        if 'category' not in pattern and 'pattern_category' in pattern:
            pattern['category'] = pattern['pattern_category']
        elif 'category' not in pattern:
            pattern['category'] = '未分类'

    def _batch_process_pattern_stats(self, patterns: List[Dict]) -> None:
        """批量处理形态历史统计数据（性能优化版）"""
        if not patterns:
            return
            
        try:
            from analysis.pattern_manager import PatternManager
            pattern_manager = PatternManager.get_instance()  # 使用单例模式
            
            # 收集需要记录的数据
            records_to_insert = []
            
            for pattern in patterns:
                pattern_name = pattern.get('pattern_name', '')
                stock_code = pattern.get('stock_code', 'UNKNOWN')
                signal_type = pattern.get('signal', 'neutral')
                confidence = _pattern_score(pattern)
                index = pattern.get('index', 0)
                price = pattern.get('price', 0.0)
                
                # iter178: 负index取最后一根冒充触发日/坏价落库拒绝
                import math as _mp
                if isinstance(index,bool) or not isinstance(index,int) or index<0:
                    continue
                if isinstance(price,bool) or not isinstance(price,(int,float)) or not _mp.isfinite(price) or price<=0:
                    continue
                # 获取触发日期
                trigger_date = None
                if hasattr(self, 'kdata') and self.kdata is not None and index < len(self.kdata):
                    try:
                        if hasattr(self.kdata.index, 'strftime'):
                            trigger_date = self.kdata.index[index].strftime('%Y-%m-%d')
                        elif isinstance(self.kdata.index[index], str):
                            trigger_date = str(self.kdata.index[index])[:10]
                    except Exception:
                        pass
                
                if trigger_date:
                    records_to_insert.append({
                        'pattern_type': pattern_name,
                        'stock_code': stock_code,
                        'signal_type': signal_type,
                        'confidence': confidence,
                        'trigger_date': trigger_date,
                        'trigger_price': price
                    })
                
                # 查询历史成功率（批量一次查询所有唯一形态）
            
            # 批量查询历史成功率
            unique_patterns = list(set([p.get('pattern_name', '') for p in patterns if p.get('pattern_name')]))
            pattern_stats = {}
            for pattern_name in unique_patterns:
                try:
                    effectiveness = pattern_manager.get_pattern_effectiveness(pattern_name, days=90)
                    if effectiveness.get('total_signals', 0) > 0:  # 真0%成功率也是证据,不丢弃
                        pattern_stats[pattern_name] = effectiveness
                except Exception:
                    pass
            
            # 更新每个形态的成功率
            for pattern in patterns:
                pattern_name = pattern.get('pattern_name', '')
                if pattern_name in pattern_stats:
                    effectiveness = pattern_stats[pattern_name]
                    historical_success_rate = effectiveness.get('success_rate', 0) / 100.0
                    pattern['success_rate'] = historical_success_rate
                    pattern['success_rate_source'] = 'historical'
                    pattern['historical_stats'] = effectiveness
                else:
                    if 'success_rate' not in pattern or pattern.get('success_rate') is None:
                        pattern['success_rate'] = None
                        pattern['success_rate_source'] = 'no_data'

            # 批量记录形态结果
            for record in records_to_insert:
                try:
                    pattern_manager.record_pattern_result(**record)
                except Exception as e:
                    logger.debug(f"记录形态结果失败: {e}")
            
            try:
                pattern_manager.cleanup_old_records(days=90, min_samples=20)
            except Exception as e:
                logger.debug(f"自动清理历史数据失败: {e}")
            
            QTimer.singleShot(100, self._async_settle_pattern_results)
                    
            logger.debug(f"批量处理完成：查询{len(unique_patterns)}个形态统计，记录{len(records_to_insert)}条数据")
            
        except Exception as e:
            logger.debug(f"批量处理历史数据失败（不影响主流程）: {e}")

    def _validate_patterns_input(self, patterns: List[Dict]) -> List[Dict]:
        """验证和清理形态输入数据"""
        if not patterns or not isinstance(patterns, list):
            logger.warning("形态列表为空或格式错误")
            return []

        valid_patterns = []
        for i, pattern in enumerate(patterns):
            if isinstance(pattern, dict) and 'name' in pattern:
                valid_patterns.append(pattern)
            else:
                logger.warning(f"跳过无效的形态数据(索引{i}): {pattern}")

        return valid_patterns

    def _generate_ml_predictions(self, patterns: List[Dict]) -> Dict:
        """生成机器学习预测（AnalysisThread版本）"""
        try:
            # 检查AI预测服务是否可用
            if hasattr(self, 'ai_prediction_service') and self.ai_prediction_service and self.current_kdata is not None:
                logger.info(f"AnalysisThread: 正在使用 {len(patterns)} 个形态进行AI预测")

                # 使用AI预测服务进行形态预测
                pattern_prediction = self.ai_prediction_service.predict_patterns(
                    self.current_kdata, patterns
                )

                # 获取预测天数
                prediction_days = getattr(self, 'prediction_days', 5)

                # 获取趋势预测
                trend_prediction = self.ai_prediction_service.predict_trend(
                    self.current_kdata, prediction_days
                )

                # 获取价格预测
                price_prediction = self.ai_prediction_service.predict_price(
                    self.current_kdata, prediction_days
                )

                # 合并预测结果
                _subs = [pattern_prediction, trend_prediction, price_prediction]
                _degraded = any(isinstance(x, dict) and (x.get('degraded') or x.get('insufficient_data')) for x in _subs)
                predictions = {
                    'direction': pattern_prediction.get('direction'),
                    'degraded': _degraded,
                    'insufficient_data': any(isinstance(x, dict) and x.get('insufficient_data') for x in _subs),
                    'fallback_reason': '子预测降级/数据不足,方向与目标价未知' if _degraded else '',
                    'confidence': None, 'score': _pattern_score(pattern_prediction),
                    'model_type': pattern_prediction.get('model_type', 'N/A'),
                    'model_path': pattern_prediction.get('model_path', 'N/A'),
                    'prediction_horizon': prediction_days,
                    'pattern_prediction': pattern_prediction,
                    'trend_prediction': trend_prediction,
                    'price_prediction': price_prediction,
                    'ai_model_used': __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(pattern_prediction.get('real_model_used')),
                    'confidence_calibrated': pattern_prediction.get('confidence_calibrated', False),
                    'timestamp': datetime.now().isoformat()
                }

                # 导入并使用中文显示名称
                try:
                    from core.services.ai_prediction_service import get_model_display_name
                    model_display_name = get_model_display_name(predictions['model_type'])
                    predictions['model_display_name'] = model_display_name
                except ImportError:
                    predictions['model_display_name'] = predictions['model_type']

                _conf = predictions.get('confidence')
                logger.info(f"AnalysisThread: 预测完成: {predictions['direction']}, "
                            f"置信度: {_conf:.2f}" if _conf is not None else
                            f"AnalysisThread: 预测完成: {predictions['direction']}, "
                            f"score(未校准): {predictions.get('score')}")
                return predictions

            else:
                # 后备预测方案
                logger.warning("AnalysisThread: AI预测服务不可用，使用后备预测方案")
                return self._generate_fallback_predictions(patterns)

        except Exception as e:
            logger.error(f"AnalysisThread: AI预测失败: {e}")
            return self._generate_fallback_predictions(patterns)

    def _generate_fallback_predictions(self, patterns: List[Dict]) -> Dict:
        """后备预测方案（AnalysisThread版本）"""
        try:
            # 简单的基于形态的预测
            if not patterns:
                return {
                    'direction': None, 'degraded': True, 'insufficient_data': True,
                    'confidence': None, 'score': None, 'confidence_calibrated': False,
                    'model_type': 'fallback',
                    'model_display_name': '后备模型',
                    'ai_model_used': False,
                    'fallback_reason': '无形态数据'
                }

            # 分析形态信号
            bullish_count = sum(1 for p in patterns if p.get('signal_type') == 'bullish')
            bearish_count = sum(1 for p in patterns if p.get('signal_type') == 'bearish')
            total_count = len(patterns)

            if bullish_count > bearish_count:
                direction = '上涨'
                confidence = min(0.6 + (bullish_count / total_count) * 0.3, 0.85)
            elif bearish_count > bullish_count:
                direction = '下跌'
                confidence = min(0.6 + (bearish_count / total_count) * 0.3, 0.85)
            elif bullish_count == 0 and bearish_count == 0:
                return {
                    'direction': None, 'degraded': True, 'insufficient_data': True,
                    'confidence': None, 'score': None, 'confidence_calibrated': False,
                    'model_type': 'pattern_analysis',
                    'model_display_name': '形态分析',
                    'ai_model_used': False,
                    'pattern_count': total_count,
                    'fallback_reason': '无方向性形态证据'
                }
            else:
                direction = '震荡'
                confidence = 0.55

            return {
                'direction': direction, 'degraded': True,
                'fallback_reason': '形态后备分析',
                'confidence': None, 'score': float(confidence), 'confidence_calibrated': False,
                'model_type': 'pattern_analysis',
                'model_display_name': '形态分析',
                'ai_model_used': False,
                'pattern_count': total_count,
                'bullish_signals': bullish_count,
                'bearish_signals': bearish_count
            }

        except Exception as e:
            logger.error(f"AnalysisThread: 后备预测失败: {e}")
            return {
                'direction': '未知',
                'confidence': None, 'score': 0.0, 'confidence_calibrated': False,
                'model_type': 'error',
                'model_display_name': '错误',
                'ai_model_used': False,
                'error': str(e)
            }

    def _calculate_statistics(self, patterns: List[Dict]) -> Dict:
        """计算统计数据 - 增强版"""
        try:
            if not patterns:
                return {
                    'total_patterns': 0,
                    'pattern_distribution': {},
                    'signal_distribution': {},
                    'confidence_stats': {}
                }

            # 基础统计
            total_patterns = len(patterns)
            buy_patterns = len(
                [p for p in patterns if p.get('signal', '') == 'buy'])
            sell_patterns = len(
                [p for p in patterns if p.get('signal', '') == 'sell'])
            neutral_patterns = total_patterns - buy_patterns - sell_patterns

            # 置信度统计
            confidences = [_pattern_score(p) for p in patterns]
            avg_confidence = np.mean(confidences)
            max_confidence = np.max(confidences)
            min_confidence = np.min(confidences)

            # 形态类型分布
            pattern_types = {}
            for pattern in patterns:
                ptype = pattern.get('pattern_name', '未知')
                pattern_types[ptype] = pattern_types.get(ptype, 0) + 1

            # 信号强度分析
            high_confidence_patterns = len(
                [p for p in patterns if _pattern_score(p) >= 0.8])
            medium_confidence_patterns = len(
                [p for p in patterns if 0.5 <= _pattern_score(p) < 0.8])
            low_confidence_patterns = len(
                [p for p in patterns if _pattern_score(p) < 0.5])

            statistics = {
                'total_patterns': total_patterns,
                'buy_patterns': buy_patterns,
                'sell_patterns': sell_patterns,
                'neutral_patterns': neutral_patterns,
                'buy_ratio': buy_patterns / total_patterns if total_patterns > 0 else 0,
                'sell_ratio': sell_patterns / total_patterns if total_patterns > 0 else 0,
                # R252-G4: 统一键名，供 _update_statistics_display 消费
                'avg_confidence': avg_confidence,
                'pattern_types': pattern_types,
                'high_confidence_count': high_confidence_patterns,
                'pattern_distribution': pattern_types,
                'signal_distribution': {
                    'buy': buy_patterns,
                    'sell': sell_patterns,
                    'neutral': neutral_patterns
                },
                'confidence_stats': {
                    'average': avg_confidence,
                    'maximum': max_confidence,
                    'minimum': min_confidence,
                    'high_confidence': high_confidence_patterns,
                    'medium_confidence': medium_confidence_patterns,
                    'low_confidence': low_confidence_patterns
                }
            }

            return statistics

        except Exception as e:
            logger.error(f"统计计算失败: {e}")
            return {}

    def _generate_alerts(self, patterns: List[Dict]) -> List[Dict]:
        """生成预警信息 - 增强版"""
        try:
            alerts = []

            for pattern in patterns:
                confidence = _pattern_score(pattern)
                signal = pattern.get('signal', 'neutral')
                pattern_name = pattern.get('pattern_name', '未知形态')

                # 高评分形态生成预警
                if confidence >= 0.8:
                    alert = {
                        'type': 'high_confidence',
                        'level': 'warning',
                        'message': f"发现高评分形态: {pattern_name} (未校准评分: {confidence:.3f})",
                        'confidence': confidence,
                        'signal': signal,
                        'pattern_name': pattern_name,
                        'timestamp': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                        'action_required': True
                    }
                    alerts.append(alert)

                # 强烈买入/卖出信号
                if signal in ['buy', 'sell'] and confidence >= 0.7:
                    action = '买入' if signal == 'buy' else '卖出'
                    alert = {
                        'type': 'strong_signal',
                        'level': 'info',
                        'message': f"强烈{action}信号: {pattern_name}",
                        'confidence': confidence,
                        'signal': signal,
                        'pattern_name': pattern_name,
                        'timestamp': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                        'action_required': True
                    }
                    alerts.append(alert)

            # 综合预警
            if len(patterns) > 5:
                alerts.append({
                    'type': 'pattern_cluster',
                    'level': 'info',
                    'message': f"检测到形态集群: 共{len(patterns)}个形态，建议重点关注",
                    'timestamp': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                    'action_required': False
                })

            return alerts

        except Exception as e:
            logger.error(f"预警生成失败: {e}")
            return []

    def _perform_historical_analysis(self, patterns: List[Dict]) -> Dict:
        """执行历史分析"""
        try:
            historical_data = {
                'pattern_frequency': {},
                'success_trends': {},
                'performance_by_period': {},
                'correlation_analysis': {},
                'summary': ''
            }

            # 分析形态出现频率
            for pattern in patterns:
                pattern_name = pattern.get('name', 'Unknown')
                if pattern_name not in historical_data['pattern_frequency']:
                    historical_data['pattern_frequency'][pattern_name] = 0
                historical_data['pattern_frequency'][pattern_name] += 1

            # R6: no historical source; do not fabricate historical
            # averages or copy current data into four period buckets.
            historical_data['success_trends'] = {}
            historical_data['performance_by_period'] = {}
            historical_data['summary'] = '历史形态数据未接入，仅显示当前识别结果。'

            # 相关性分析
            if len(patterns) > 1:
                pattern_names = [p.get('name', 'Unknown') for p in patterns]
                unique_patterns = list(set(pattern_names))

                for i, pattern1 in enumerate(unique_patterns[:3]):
                    for pattern2 in unique_patterns[i+1:4]:
                        correlation_key = f"{pattern1} vs {pattern2}"
                        historical_data['correlation_analysis'][correlation_key] = {
                            'correlation': None,
                            'interpretation': '数据不足，无法计算相关性'
                        }

            # 生成历史分析摘要
            total_patterns = len(patterns)
            _sr=[p['success_rate'] for p in patterns if isinstance(p.get('success_rate'),(int,float)) and p['success_rate']==p['success_rate'] and abs(p['success_rate'])!=float('inf')]
            avg_success = float(np.mean(_sr)) if _sr else None
            most_frequent = max(historical_data['pattern_frequency'].items(), key=lambda x: x[1]) if historical_data['pattern_frequency'] else ('无', 0)

            historical_data['summary'] = f"""
历史分析摘要:
- 检测到 {total_patterns} 个形态信号
- 平均成功率: {f'{avg_success:.1%}' if avg_success is not None else '未统计'}
- 最频繁形态: {most_frequent[0]} (出现{most_frequent[1]}次)
- 历史表现趋势: {'未统计' if avg_success is None else '良好' if avg_success > 0.6 else '一般' if avg_success > 0.4 else '需改进'}
- 建议: {'成功率未统计,谨慎参考' if avg_success is None else '可以积极关注' if avg_success > 0.6 else '谨慎参考' if avg_success > 0.4 else '建议观望'}
"""

            return historical_data

        except Exception as e:
            logger.error(f"历史分析失败: {e}")
            return {
                'error': str(e),
                'summary': '历史分析失败'
            }


class ProfessionalScanThread(QThread):
    """专业扫描专用线程"""

    progress_updated = pyqtSignal(int, str)  # 进度更新信号
    analysis_completed = pyqtSignal(dict)  # 分析完成信号
    error_occurred = pyqtSignal(str)  # 错误信号
    pattern_stats_ready = pyqtSignal(list, object)  # 形态统计数据就绪信号（线程安全）

    def __init__(self, pattern_tab):
        super().__init__()
        self.pattern_tab = pattern_tab
        # log_manager已迁移到Loguru
        self.is_cancelled = False

    def cancel(self):
        """取消扫描"""
        self.is_cancelled = True

    def run(self):
        """在独立线程中执行专业扫描"""
        try:
            logger.info("专业扫描线程启动")
            self.progress_updated.emit(0, "开始专业扫描...")

            if self.is_cancelled:
                return

            # 执行真实的形态识别
            self.progress_updated.emit(20, "正在执行形态识别...")
            patterns = self._execute_pattern_recognition()

            if self.is_cancelled:
                return

            # 过滤高质量形态
            self.progress_updated.emit(60, "正在过滤高质量形态...")
            high_quality_patterns = self._filter_high_quality_patterns(patterns)

            if self.is_cancelled:
                return

            # 获取kdata供批量处理使用
            kdata = None
            if hasattr(self, 'pattern_tab') and self.pattern_tab is not None:
                if hasattr(self.pattern_tab, 'current_kdata') and self.pattern_tab.current_kdata is not None:
                    kdata = self.pattern_tab.current_kdata
                elif hasattr(self.pattern_tab, 'kdata') and self.pattern_tab.kdata is not None:
                    kdata = self.pattern_tab.kdata

            # 通过信号通知主线程处理历史统计数据（线程安全）
            if patterns:
                self.pattern_stats_ready.emit(patterns, kdata)

            if self.is_cancelled:
                return

            # 格式化结果
            self.progress_updated.emit(80, "正在格式化结果...")
            formatted_results = self._format_results(patterns, high_quality_patterns)

            if self.is_cancelled:
                return

            # 完成
            self.progress_updated.emit(100, "专业扫描完成")
            self.analysis_completed.emit(formatted_results)
            logger.info(f" 专业扫描完成，检测到 {len(patterns)} 个形态")

        except Exception as e:
            if getattr(self, 'is_cancelled', False):
                return
            logger.error(f" 专业扫描线程执行失败: {e}")
            logger.error(traceback.format_exc())
            self.error_occurred.emit(f"专业扫描失败: {str(e)}")

    def _execute_pattern_recognition(self):
        """执行真实的形态识别"""
        try:

            # 创建识别器
            recognizer = EnhancedPatternRecognizer(debug_mode=True)

            # 获取参数 - 安全访问
            sensitivity = 0.7
            confidence_threshold = 0.3
            kdata = None
            
            if hasattr(self, 'pattern_tab') and self.pattern_tab is not None:
                if hasattr(self.pattern_tab, 'sensitivity_slider'):
                    sensitivity = self.pattern_tab.sensitivity_slider.value() / 100.0
                if hasattr(self.pattern_tab, 'min_confidence'):
                    confidence_threshold = self.pattern_tab.min_confidence.value()
                if hasattr(self.pattern_tab, 'current_kdata') and self.pattern_tab.current_kdata is not None:
                    kdata = self.pattern_tab.current_kdata

            # 如果从pattern_tab获取失败，尝试其他方式
            if kdata is None:
                if hasattr(self, 'kdata') and self.kdata is not None:
                    kdata = self.kdata
            
            if kdata is None:
                raise ValueError("无法获取K线数据")

            logger.info(f" 执行形态识别，评分阈值: {confidence_threshold}")

            # 执行识别
            raw_patterns = recognizer.identify_patterns(
                kdata,
                confidence_threshold=confidence_threshold,
                pattern_types=None  # 识别所有类型
            )

            # 处理结果
            processed_patterns = []
            for pattern in raw_patterns:
                if self.is_cancelled:
                    break

                if hasattr(pattern, 'to_dict'):
                    pattern_dict = pattern.to_dict()
                else:
                    pattern_dict = pattern

                # 格式化为标准格式，确保主图显示兼容
                formatted_pattern = {
                    'name': pattern_dict.get('pattern_name', pattern_dict.get('name', pattern_dict.get('type', '未知形态'))),
                    'category': pattern_dict.get('pattern_category', pattern_dict.get('category', '未分类')),
                    'confidence': None, 'score': _pattern_score(pattern_dict),
                    'success_rate': pattern_dict.get('success_rate'),  # 无实测保持None,不编造0.7
                    'risk_level': pattern_dict.get('risk_level', 'medium'),
                    'signal_type': pattern_dict.get('signal', pattern_dict.get('signal_type', 'neutral')),
                    'start_date': pattern_dict.get('datetime', pattern_dict.get('start_date', '')),
                    'end_date': pattern_dict.get('end_date', ''),
                    'price_change': self.pattern_tab._calculate_price_change() if hasattr(self, 'pattern_tab') and self.pattern_tab else "+0.00%",
                    'target_price': self.pattern_tab._calculate_target_price(pattern_dict.get('pattern_name', ''), pattern_dict.get('signal')) if hasattr(self, 'pattern_tab') and self.pattern_tab else "N/A",
                    'recommendation': self.pattern_tab._get_recommendation(pattern_dict.get('pattern_name', ''), _pattern_score(pattern_dict)) if hasattr(self, 'pattern_tab') and self.pattern_tab else "继续观察",
                    'real_data': _kdata_real_data(getattr(self, 'kdata', None))[0],
                    'real_data_source': _kdata_real_data(getattr(self, 'kdata', None))[1],
                    # 主图显示需要的字段
                    'index': pattern_dict.get('index', pattern_dict.get('start_index')),
                    'start_index': pattern_dict.get('start_index'),
                    'end_index': pattern_dict.get('end_index'),
                    'coordinates': pattern_dict.get('coordinates', []),
                    'price': pattern_dict.get('price', pattern_dict.get('close_price')),
                    'datetime': pattern_dict.get('datetime')
                }
                processed_patterns.append(formatted_pattern)

            return processed_patterns

        except Exception as e:
            logger.error(f" 形态识别执行失败: {e}")
            raise

    def _filter_high_quality_patterns(self, patterns):
        """过滤高质量形态"""
        if not patterns:
            return []

        # 过滤高质量形态
        high_quality = [
            p for p in patterns
            if _pattern_score(p) > 0.7 and isinstance(p.get('success_rate'),(int,float)) and p['success_rate'] > 0.6
        ]

        logger.info(f" 从 {len(patterns)} 个形态中过滤出 {len(high_quality)} 个高质量形态")
        return high_quality

    def _format_results(self, all_patterns, high_quality_patterns):
        """格式化结果，确保兼容性"""
        timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        pattern_start=None
        if hasattr(self, 'pattern_tab') and self.pattern_tab is not None:
            try: pattern_start = self.pattern_tab._get_pattern_start_date()
            except Exception: pass
        
        return {
            'patterns': high_quality_patterns if high_quality_patterns else all_patterns,
            'scan_type': 'professional',
            'quality_filter': 'high' if high_quality_patterns else 'all',
            'message': f'专业扫描完成，发现{len(high_quality_patterns)}个高质量形态' if high_quality_patterns else f'未发现高质量形态，显示所有{len(all_patterns)}个检测结果',
            'total_patterns': len(all_patterns),
            'high_quality_count': len(high_quality_patterns),
            'timestamp': timestamp, 'pattern_start_date': pattern_start
        }


class PatternAnalysisTabPro(BaseAnalysisTab):
    """专业级形态分析标签页 - 对标同花顺、Wind等专业软件"""
    # 主图更新信号
    pattern_chart_update = pyqtSignal(list)  # 发送形态到主图

    # 专业级信号
    pattern_detected = pyqtSignal(dict)  # 形态检测信号
    pattern_confirmed = pyqtSignal(dict)  # 形态确认信号
    pattern_alert = pyqtSignal(str, dict)  # 形态预警信号
    pattern_selected = pyqtSignal(int)  # 形态选择信号
    ml_prediction_ready = pyqtSignal(dict)  # 机器学习预测就绪

    def __init__(self, config_manager=None, event_bus=None, stock_code=None, stock_name=None):
        """初始化专业级形态分析"""
        import time
        start_total = time.time()
        
        logger.info("[DEBUG] PatternAnalysisTabPro __init__ 开始...")
        
        # 初始化K线数据属性
        self.stock_code = stock_code or ''
        self.stock_name = stock_name or ''
        self.kdata = None
        self.current_kdata = None

        # 初始化 PatternManager - 使用单例模式
        logger.info("[DEBUG] 开始初始化 PatternManager...")
        start = time.time()
        self.pattern_manager = PatternManager.get_instance()
        logger.info(f"[DEBUG] PatternManager 初始化完成，耗时: {time.time() - start:.2f}秒")

        # 初始化回测结果管理器 - 从服务容器获取单例
        logger.info("[DEBUG] 开始获取 BacktestResultManager...")
        start = time.time()
        self.backtest_result_manager = self._get_backtest_result_manager()
        logger.info(f"[DEBUG] BacktestResultManager 获取完成，耗时: {time.time() - start:.2f}秒")

        # 初始化专业级形态数据结构
        logger.info("[DEBUG] 开始初始化专业形态数据...")
        start = time.time()
        self._initialize_professional_patterns()
        logger.info(f"[DEBUG] 专业形态数据初始化完成，耗时: {time.time() - start:.2f}秒")

        # 机器学习模型配置
        self.ml_config = {
            'enabled': True,
            'model_type': 'ensemble',  # ensemble, lstm, transformer
            'confidence_threshold': 0.7,
            'prediction_horizon': 5,  # 预测未来5个交易日
            'feature_window': 20,  # 特征窗口长度
        }

        # 专业级缓存
        self.pattern_cache = {}
        self.ml_predictions = {}
        self.pattern_history = []
        self.incremental_feature_names = [
            "return_1", "return_5", "momentum_10", "price_change",
            "high_low_spread", "close_open_ratio", "volatility_5", "volatility_20",
            "sma_ratio_5_20", "ema_ratio_12_26", "volume_zscore",
            "volume_acceleration", "bollinger_width", "avg_true_range"
        ]
        self.incremental_features_table = None

        self.event_bus = event_bus

        # AI预测服务
        self.ai_prediction_service = None

        logger.info("[DEBUG] 调用 super().__init__() 之前...")
        import time
        start = time.time()
        super().__init__(config_manager)
        logger.info(f"[DEBUG] super().__init__() 完成，耗时: {time.time() - start:.2f}秒")

        # 确保kdata属性在父类初始化后再次设置
        if not hasattr(self, 'kdata'):
            self.kdata = None
        if not hasattr(self, 'current_kdata'):
            self.current_kdata = None

        # 初始化AI预测服务
        self._initialize_ai_service()

    def _setup_responsive_constraints(self):
        """使用统一的响应式约束系统注册组件"""
        if hasattr(self, 'status_frame'):
            self._register_responsive_component('status_bar', self.status_frame)

    def _connect_parent_signals(self):
        """连接父组件信号 - 修复专业扫描无响应问题"""
        try:
            if hasattr(self, 'parent_widget') and self.parent_widget:
                # 连接父组件的analysis_completed信号到本组件的处理方法
                if hasattr(self.parent_widget, 'analysis_completed'):
                    self.parent_widget.analysis_completed.connect(self.on_analysis_completed)
                    logger.info("已连接parent_widget的analysis_completed信号")

                # 连接父组件的error_occurred信号
                if hasattr(self.parent_widget, 'error_occurred'):
                    self.parent_widget.error_occurred.connect(self.on_analysis_error)
                    logger.info("已连接parent_widget的error_occurred信号")
        except Exception as e:
            logger.warning(f" 连接parent_widget信号失败: {e}")

    def set_parent_widget(self, parent_widget):
        """设置父组件并连接信号"""
        super().set_parent_widget(parent_widget)
        # 连接父组件信号
        self._connect_parent_signals()

    def set_stock_info(self, stock_code, stock_name):
        """设置股票信息"""
        self.stock_code = stock_code or ''
        self.stock_name = stock_name or ''
        logger.info(f"更新股票信息: {self.stock_name} ({self.stock_code})")

    def _get_backtest_result_manager(self):
        """从服务容器获取 BacktestResultManager 单例"""
        try:
            from core.containers import get_service_container
            from core.services.backtest_result_manager import BacktestResultManager
            container = get_service_container()
            return container.resolve(BacktestResultManager)
        except Exception as e:
            logger.warning(f"无法从服务容器获取BacktestResultManager，回退到直接创建: {e}")
            # HVD-241-P0-C-2c (R241-C 子智能体): 容器 resolve 失败时禁止裸建
            # Why: 裸建实例不注册容器 → 退出链无人 dispose → DuckDB 连接引用泄漏
            # Fix: return None, 调用方已有 None 容错 (R241-C 审计确认)
            return None

    def _initialize_professional_patterns(self):
        """初始化专业级形态数据结构"""
        import time
        try:
            logger.info("[DEBUG] _initialize_professional_patterns 开始...")
            
            # 从PatternManager获取所有形态配置
            logger.info("[DEBUG] 调用 get_all_patterns...")
            start = time.time()
            all_patterns = self.pattern_manager.get_all_patterns(active_only=True)
            logger.info(f"[DEBUG] get_all_patterns 完成，耗时: {time.time() - start:.2f}秒，返回 {len(all_patterns)} 条")
            
            # 按类别组织形态数据
            self.professional_patterns = {}
            
            logger.info("[DEBUG] 开始组织形态数据...")
            for pattern_config in all_patterns:
                category = pattern_config.category
                if category not in self.professional_patterns:
                    self.professional_patterns[category] = {}

                pattern_info = {
                    'name': pattern_config.name,
                    'english_name': pattern_config.english_name,
                    'description': pattern_config.description,
                    'signal_type': pattern_config.signal_type.value if hasattr(pattern_config.signal_type, 'value') else str(pattern_config.signal_type),
                    'success_rate': pattern_config.success_rate,
                    'risk_level': getattr(pattern_config, 'risk_level', 'medium'),
                    'confidence_threshold': pattern_config.confidence_threshold,
                    'min_periods': pattern_config.min_periods,
                    'max_periods': pattern_config.max_periods,
                }

                self.professional_patterns[category][pattern_config.name] = pattern_info

            logger.info(f"[DEBUG] 形态数据组织完成，共 {len(self.professional_patterns)} 个类别")

            logger.info(f" 已加载 {len(all_patterns)} 个专业形态，分为 {len(self.professional_patterns)} 个类别")

        except Exception as e:
            logger.error(f" 初始化专业形态数据失败: {e}")
            # 提供默认的形态数据结构
            self.professional_patterns = {
                'candlestick': {
                    '锤子线': {'success_rate': None, 'risk_level': 'medium'},
                    '上吊线': {'success_rate': None, 'risk_level': 'medium'},
                    '十字星': {'success_rate': None, 'risk_level': 'low'},
                },
                'complex': {
                    '头肩顶': {'success_rate': None, 'risk_level': 'high'},
                    '双顶': {'success_rate': None, 'risk_level': 'medium'},
                    '三角形': {'success_rate': None, 'risk_level': 'medium'},
                },
                'trend': {
                    '上升趋势': {'success_rate': None, 'risk_level': 'low'},
                    '下降趋势': {'success_rate': None, 'risk_level': 'high'},
                    '横盘整理': {'success_rate': None, 'risk_level': 'low'},
                }
            }

    def _initialize_ai_service(self):
        """初始化AI预测服务"""
        try:
            from core.containers import get_service_container
            from core.services.ai_prediction_service import AIPredictionService

            service_container = get_service_container()
            self.ai_prediction_service = service_container.resolve(AIPredictionService)
            logger.info("AI预测服务初始化成功")
        except Exception as e:
            logger.warning(f" AI预测服务初始化失败: {e}")
            self.ai_prediction_service = None

    def create_ui(self):
        """创建专业级用户界面"""
        layout = QVBoxLayout(self)

        # 专业工具栏
        self._create_professional_toolbar(layout)

        # 主要分析区域
        main_splitter = QSplitter(Qt.Horizontal)

        # 左侧：形态识别控制面板
        left_panel = self._create_control_panel()
        main_splitter.addWidget(left_panel)

        # 右侧：结果展示区域
        right_panel = self._create_results_panel()
        main_splitter.addWidget(right_panel)

        main_splitter.setSizes([300, 700])
        layout.addWidget(main_splitter)

        # 底部状态栏
        self._create_status_bar(layout)

    def _create_professional_toolbar(self, layout):
        """创建专业工具栏"""
        toolbar = QFrame()
        toolbar.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        toolbar.setFrameStyle(QFrame.StyledPanel)

        toolbar_layout = QVBoxLayout(toolbar)
        toolbar_layout.setSpacing(4)
        toolbar_layout.setContentsMargins(4, 4, 4, 4)

        # 快速分析组
        quick_group = QGroupBox("快速分析")

        quick_layout = QHBoxLayout(quick_group)

        # 一键分析按钮
        one_click_btn = QPushButton("一键分析")
        one_click_btn.setStyleSheet("""
            QPushButton {
                background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                    stop:0 #28a745, stop:1 #1e7e34);
                color: white; font-weight: bold; padding: 8px 16px;
                border-radius: 4px; border: none;
            }
            QPushButton:hover { background: #218838; }
            QPushButton:pressed { background: #1e7e34; }
        """)
        one_click_btn.clicked.connect(self.one_click_analysis)

        # AI预测按钮
        ai_predict_btn = QPushButton("AI预测")
        ai_predict_btn.setStyleSheet("""
            QPushButton {
                background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                    stop:0 #6f42c1, stop:1 #5a32a3);
                color: white; font-weight: bold; padding: 8px 16px;
                border-radius: 4px; border: none;
            }
            QPushButton:hover { background: #5a32a3; }
        """)
        ai_predict_btn.clicked.connect(self.ai_prediction)

        # 专业扫描按钮
        pro_scan_btn = QPushButton("专业扫描")
        pro_scan_btn.setStyleSheet("""
            QPushButton {
                background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                    stop:0 #17a2b8, stop:1 #138496);
                color: white; font-weight: bold; padding: 8px 16px;
                border-radius: 4px; border: none;
            }
            QPushButton:hover { background: #138496; }
        """)
        pro_scan_btn.clicked.connect(self.professional_scan)

        quick_layout.addWidget(one_click_btn)
        quick_layout.addWidget(ai_predict_btn)
        quick_layout.addWidget(pro_scan_btn)

        stats_btn = QPushButton("形态统计")
        stats_btn.setStyleSheet("""
            QPushButton {
                background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                    stop:0 #ffc107, stop:1 #e0a800);
                color: white; font-weight: bold; padding: 8px 16px;
                border-radius: 4px; border: none;
            }
            QPushButton:hover { background: #e0a800; }
        """)
        stats_btn.clicked.connect(self.show_pattern_statistics)
        quick_layout.addWidget(stats_btn)

        toolbar_layout.addWidget(quick_group)

        # 高级设置组
        advanced_group = QGroupBox("高级设置")
        advanced_layout = QVBoxLayout(advanced_group)

        # 第一行：灵敏度设置
        sensitivity_row = QHBoxLayout()
        sensitivity_row.setSpacing(10)
        
        lmdQl = QLabel("灵敏度:")
        lmdQl.setFixedWidth(45)
        lmdQl.setStyleSheet("padding: 2px 0;")
        sensitivity_row.addWidget(lmdQl)
        
        self.sensitivity_slider = QSlider(Qt.Horizontal)
        self.sensitivity_slider.setFixedSize(200, 16)
        self.sensitivity_slider.setRange(0, 100)
        self.sensitivity_slider.setValue(70)
        
        tooltip_text = (
            "形态识别灵敏度\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "较低 (0-30%):  保守模式，信号精准\n"
            "中等 (40-70%): 平衡模式，推荐默认\n"
            "较高 (80-100%): 激进模式，信号多样\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "自动联动评分筛选"
        )
        self.sensitivity_slider.setToolTip(tooltip_text)
        sensitivity_row.addWidget(self.sensitivity_slider)
        
        self.sensitivity_label = QLabel("70%")
        self.sensitivity_label.setFixedWidth(35)
        self.sensitivity_label.setStyleSheet("padding: 2px 0;")
        self.sensitivity_label.setToolTip("当前灵敏度对应的识别阈值")
        sensitivity_row.addWidget(self.sensitivity_label)
        
        self.sensitivity_slider.valueChanged.connect(self._on_sensitivity_changed)
        
        self.realtime_cb = QCheckBox("实时监控")
        self.realtime_cb.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.realtime_cb.setToolTip("启用实时形态监控和预警")
        sensitivity_row.addWidget(self.realtime_cb)
        
        self.enable_ml_cb = QCheckBox("机器学习预测")
        self.enable_ml_cb.setChecked(True)
        self.enable_ml_cb.setToolTip("启用AI驱动的形态预测功能")
        sensitivity_row.addWidget(self.enable_ml_cb)
        
        self.enable_alerts_cb = QCheckBox("形态预警")
        self.enable_alerts_cb.setChecked(True)
        self.enable_alerts_cb.setToolTip("识别到关键形态时发送预警通知")
        sensitivity_row.addWidget(self.enable_alerts_cb)
        
        self.historical_analysis_cb = QCheckBox("历史分析")
        self.historical_analysis_cb.setToolTip("包含历史形态的统计和分析")
        sensitivity_row.addWidget(self.historical_analysis_cb)
        
        sensitivity_row.addStretch()
        
        advanced_layout.addLayout(sensitivity_row)
        
        # 第二行：筛选条件
        filter_row = QHBoxLayout()
        filter_row.setSpacing(10)
        
        confidence_label = QLabel("置信度:")
        confidence_label.setFixedWidth(45)
        filter_row.addWidget(confidence_label)
        
        self.min_confidence = QDoubleSpinBox()
        self.min_confidence.setRange(0.0, 1.0)
        self.min_confidence.setSingleStep(0.01)
        self.min_confidence.setValue(0.3)
        self.min_confidence.setFixedWidth(60)
        filter_row.addWidget(self.min_confidence)
        
        filter_row.addWidget(QLabel("至"))
        
        self.max_confidence = QDoubleSpinBox()
        self.max_confidence.setRange(0.0, 1.0)
        self.max_confidence.setSingleStep(0.01)
        self.max_confidence.setValue(1.0)
        self.max_confidence.setFixedWidth(60)
        filter_row.addWidget(self.max_confidence)
        
        filter_row.addSpacing(20)
        
        success_label = QLabel("成功率:")
        success_label.setFixedWidth(45)
        filter_row.addWidget(success_label)
        
        self.min_success = QDoubleSpinBox()
        self.min_success.setRange(0.0, 1.0)
        self.min_success.setSingleStep(0.01)
        self.min_success.setValue(0.3)
        self.min_success.setFixedWidth(60)
        filter_row.addWidget(self.min_success)
        
        filter_row.addWidget(QLabel("至"))
        
        self.max_success = QDoubleSpinBox()
        self.max_success.setRange(0.0, 1.0)
        self.max_success.setSingleStep(0.01)
        self.max_success.setValue(1.0)
        self.max_success.setFixedWidth(60)
        filter_row.addWidget(self.max_success)
        
        filter_row.addSpacing(20)
        
        risk_label = QLabel("风险等级:")
        risk_label.setFixedWidth(60)
        filter_row.addWidget(risk_label)
        
        self.risk_combo = QComboBox()
        self.risk_combo.addItems(["全部", "低风险", "中风险", "高风险"])
        self.risk_combo.setFixedWidth(80)
        filter_row.addWidget(self.risk_combo)
        
        filter_row.addStretch()
        
        advanced_layout.addLayout(filter_row)

        # 第三行：自动扫描选项（默认勾选，保证 set_kdata 后自动形态识别可触发）
        auto_scan_row = QHBoxLayout()
        auto_scan_row.setSpacing(10)
        self.auto_scan_checkbox = QCheckBox("自动扫描")
        self.auto_scan_checkbox.setChecked(True)
        self.auto_scan_checkbox.setToolTip("数据更新后自动执行形态识别")
        auto_scan_row.addWidget(self.auto_scan_checkbox)
        auto_scan_row.addStretch()
        advanced_layout.addLayout(auto_scan_row)

        toolbar_layout.addWidget(advanced_group)

        layout.addWidget(toolbar)

    def _create_control_panel(self):
        """创建控制面板"""
        scroll_area = QScrollArea()
        scroll_area.setWidgetResizable(True)
        scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll_area.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        scroll_area.setStyleSheet("""
            QScrollArea {
                border: none;
                background: transparent;
            }
            QScrollBar:vertical {
                background: rgba(45, 55, 72, 0.3);
                width: 8px;
                border-radius: 4px;
            }
            QScrollBar::handle:vertical {
                background: rgba(66, 153, 225, 0.6);
                border-radius: 4px;
                min-height: 30px;
            }
            QScrollBar::handle:vertical:hover {
                background: rgba(66, 153, 225, 0.8);
            }
        """)

        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(5, 5, 5, 5)
        layout.setSpacing(8)

        # 形态类型选择
        type_layout = QVBoxLayout()

        self.pattern_tree = QTreeWidget()
        self.pattern_tree.setSizeAdjustPolicy(QAbstractItemView.AdjustToContents)
        self.pattern_tree.setHeaderLabel("形态分类")
        self._populate_pattern_tree()
        # 允许用户多选
        self.pattern_tree.setSelectionMode(QAbstractItemView.MultiSelection)
        type_layout.addWidget(self.pattern_tree)

        layout.addLayout(type_layout)

        # 预留区域（高级选项已移至顶部高级设置）
        layout.addStretch()
        layout.addStretch()

        scroll_area.setWidget(panel)
        return scroll_area

    def _create_results_panel(self):
        """创建结果展示面板"""
        panel = QWidget()
        layout = QVBoxLayout(panel)

        # 结果标签页
        self.results_tabs = QTabWidget()

        # 形态识别结果
        patterns_tab = self._create_patterns_tab()
        self.results_tabs.addTab(patterns_tab, "形态识别")

        # AI预测结果
        prediction_tab = self._create_prediction_tab()
        self.results_tabs.addTab(prediction_tab, "AI预测")

        # 统计分析
        stats_tab = self._create_statistics_tab()
        self.results_tabs.addTab(stats_tab, "统计分析")

        # 历史回测
        backtest_tab = self._create_backtest_tab()
        self.results_tabs.addTab(backtest_tab, "历史回测")

        # 增量特征
        incremental_tab = self._create_incremental_features_tab()
        self.results_tabs.addTab(incremental_tab, "增量特征")

        layout.addWidget(self.results_tabs)
        return panel

    def _create_patterns_tab(self):
        """创建形态识别标签页 - 完全重写版"""
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(5, 5, 5, 5)
        layout.setSpacing(5)

        # 创建更高效的表格
        self.patterns_table = QTableWidget(0, 10)
        self.patterns_table.setAlternatingRowColors(True)
        self.patterns_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.patterns_table.setEditTriggers(QTableWidget.NoEditTriggers)  # 设置为只读
        self.patterns_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.patterns_table.setSortingEnabled(True)
        self.patterns_table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.patterns_table.customContextMenuRequested.connect(self.show_pattern_context_menu)
        self.patterns_table.cellClicked.connect(self._on_pattern_cell_clicked)

        # 设置列标题
        column_headers = ["形态名称", "类型", "未校准评分", "成功率", "信号", "位置", "区间", "价格", "目标价", "建议"]
        self.patterns_table.setHorizontalHeaderLabels(column_headers)

        # 设置列宽
        header = self.patterns_table.horizontalHeader()
        header.setStretchLastSection(True)
        header.setSectionResizeMode(QHeaderView.Interactive)

        # 添加表格到布局
        layout.addWidget(self.patterns_table, 1)

        # 操作按钮区域
        buttons_layout = QHBoxLayout()
        buttons_layout.setContentsMargins(0, 5, 0, 0)
        buttons_layout.setSpacing(10)

        # 按钮创建函数
        def create_button(text, icon_code=None, tooltip=None, callback=None):
            btn = QPushButton(text)
            btn.setCursor(Qt.PointingHandCursor)
            if icon_code:
                btn.setText(f"{icon_code} {text}")
            if tooltip:
                btn.setToolTip(tooltip)
            if callback:
                btn.clicked.connect(callback)
            btn.setMinimumWidth(100)
            return btn

        # 创建操作按钮:export_patterns/show_pattern_detail 尚未接入(pass),
        # 禁用+标注未接入,不承诺功能;接入真实现后再启用
        export_btn = create_button("导出结果（未接入）", "", "导出功能未接入,暂不可用", self.export_patterns)
        export_btn.setEnabled(False)
        detail_btn = create_button("查看详情（未接入）", "", "查看详情功能未接入,暂不可用", self.show_pattern_detail)
        detail_btn.setEnabled(False)

        buttons_layout.addWidget(export_btn)
        buttons_layout.addWidget(detail_btn)
        buttons_layout.addStretch()

        layout.addLayout(buttons_layout)

        return widget

    def _create_prediction_tab(self):
        """创建AI预测标签页"""
        widget = QWidget()
        layout = QVBoxLayout(widget)

        # 预测结果展示
        self.prediction_text = QTextEdit()
        self.prediction_text.setReadOnly(True)

        layout.addWidget(self.prediction_text)

        # 预测配置
        config_group = QGroupBox("预测配置")
        config_layout = QFormLayout(config_group)

        # 预测天数 - 从数据库配置加载
        self.prediction_days = QSpinBox()
        self.prediction_days.setRange(1, 30)
        self.prediction_days.setValue(5)  # 默认值，会被数据库配置覆盖
        self.prediction_days.valueChanged.connect(self._on_prediction_days_changed)
        config_layout.addRow("预测天数:", self.prediction_days)

        # 模型类型 - 从数据库配置加载，显示汉语名称
        self.model_combo = QComboBox()
        # 使用汉语显示，但value仍为英文key
        model_items = [
            ("集成模型", "ensemble"),
            ("深度学习", "deep_learning"),
            ("统计模型", "statistical"),
            ("规则模型", "rule_based")
        ]
        for display_name, value in model_items:
            self.model_combo.addItem(display_name, value)

        self.model_combo.currentTextChanged.connect(self._on_model_type_changed)
        config_layout.addRow("模型类型:", self.model_combo)

        # 评分阈值 - 可编辑
        self.confidence_threshold = QDoubleSpinBox()
        self.confidence_threshold.setRange(0.1, 1.0)
        self.confidence_threshold.setSingleStep(0.05)
        self.confidence_threshold.setDecimals(2)
        self.confidence_threshold.setValue(0.70)
        self.confidence_threshold.valueChanged.connect(self._on_confidence_threshold_changed)
        config_layout.addRow("评分阈值:", self.confidence_threshold)

        # 按钮区域 - 水平布局
        buttons_layout = QHBoxLayout()

        predict_btn = QPushButton("开始预测")
        predict_btn.clicked.connect(self.start_prediction)
        buttons_layout.addWidget(predict_btn)

        ai_config_btn = QPushButton("AI预测配置")
        ai_config_btn.setToolTip("打开AI预测系统配置管理界面")
        ai_config_btn.clicked.connect(self._open_ai_config_dialog)
        buttons_layout.addWidget(ai_config_btn)

        buttons_widget = QWidget()
        buttons_widget.setLayout(buttons_layout)
        config_layout.addRow(buttons_widget)

        layout.addWidget(config_group)

        # 加载配置到UI控件
        self._load_config_to_ui()

        return widget

    def _load_config_to_ui(self):
        """从数据库配置加载到UI控件"""
        try:
            from db.models.ai_config_models import get_ai_config_manager
            config_manager = get_ai_config_manager()

            # 加载模型配置
            model_config = config_manager.get_config('model_config')
            if model_config:
                # 设置预测天数
                prediction_horizon = model_config.get('prediction_horizon', 5)
                self.prediction_days.setValue(prediction_horizon)

                # 设置模型类型
                model_type = model_config.get('model_type', 'ensemble')
                # 根据英文值找到对应的索引
                for i in range(self.model_combo.count()):
                    if self.model_combo.itemData(i) == model_type:
                        # 暂时断开信号连接，避免递归更新
                        self.model_combo.currentTextChanged.disconnect()
                        self.model_combo.setCurrentIndex(i)
                        self.model_combo.currentTextChanged.connect(self._on_model_type_changed)
                        break

                # 设置评分阈值显示
                confidence_threshold = model_config.get('confidence_threshold', 0.7)
                self.confidence_threshold.setValue(confidence_threshold)

                # 设置灵敏度滑块
                sensitivity_value = model_config.get('pattern_sensitivity', 70)
                if hasattr(self, 'sensitivity_slider'):
                    self.sensitivity_slider.valueChanged.disconnect()
                    self.sensitivity_slider.setValue(sensitivity_value)
                    self.sensitivity_slider.valueChanged.connect(self._on_sensitivity_changed)
                    # 同步更新标签
                    sensitivity = sensitivity_value / 100.0
                    self.sensitivity_label.setText(f"{sensitivity_value}%")
                    self.sensitivity_label.setToolTip(f"当前识别阈值: {sensitivity:.0%}\n信号数量与灵敏度成正比")

            logger.info("UI控件配置已从数据库加载")

        except Exception as e:
            logger.warning(f"从数据库加载UI配置失败，使用默认值: {e}")

    def _on_sensitivity_changed(self, value):
        """灵敏度滑块值变更处理 - 联动评分筛选"""
        sensitivity = value / 100.0
        
        if value <= 30:
            min_conf = 0.5
            mode_desc = "保守模式(只显示高评分形态)"
        elif value <= 70:
            min_conf = 0.3
            mode_desc = "平衡模式(默认)"
        else:
            min_conf = 0.1
            mode_desc = "激进模式(显示更多信号)"
        
        if hasattr(self, 'min_confidence'):
            old_val = self.min_confidence.value()
            self.min_confidence.setValue(min_conf)
            logger.info(f"灵敏度调整 {value}% → 评分筛选自动调整为 {min_conf:.0%} ({mode_desc})")
        
        self.sensitivity_label.setText(f"{value}%")
        self.sensitivity_label.setToolTip(
            f"灵敏度: {value}%\n"
            f"模式: {mode_desc}\n"
            f"评分筛选: {min_conf:.0%}\n"
            f"─────────────────\n"
            f"低(0-30%): 保守模式，信号精准\n"
            f"中(40-70%): 平衡模式，推荐默认\n"
            f"高(80-100%): 激进模式，信号多样"
        )
        logger.debug(f"灵敏度已调整为: {value}% ({mode_desc})")

        try:
            from db.models.ai_config_models import get_ai_config_manager
            config_manager = get_ai_config_manager()

            model_config = config_manager.get_config('model_config') or {}
            model_config['pattern_sensitivity'] = value
            config_manager.update_config('model_config', model_config, 'UI调整')

        except Exception as e:
            logger.warning(f"保存灵敏度配置失败: {e}")

    def _on_prediction_days_changed(self, value):
        """预测天数变更处理"""
        try:
            config_manager = get_ai_config_manager()

            # 更新数据库中的配置
            model_config = config_manager.get_config('model_config') or {}
            model_config['prediction_horizon'] = value
            config_manager.update_config('model_config', model_config, 'UI调整')

            logger.info(f"预测天数已更新为: {value}")

        except Exception as e:
            logger.error(f"更新预测天数配置失败: {e}")

    def _on_model_type_changed(self, display_name):
        """模型类型变更处理"""
        # === 详细调试日志 ===
        logger.info("="*80)
        logger.info("UI模型切换 - _on_model_type_changed 开始")
        logger.info(f" 显示名称: {display_name}")
        logger.info("="*80)
        # === 调试日志结束 ===

        try:
            # 获取实际的英文值
            model_type = self.model_combo.currentData()
            if not model_type:
                logger.warning("模型类型为空，退出处理")
                return

            logger.info(f" 获取到模型类型: {model_type}")

            config_manager = get_ai_config_manager()

            # 更新数据库中的配置
            model_config = config_manager.get_config('model_config') or {}
            logger.info(f" 当前数据库配置: {model_config}")

            model_config['model_type'] = model_type
            config_manager.update_config('model_config', model_config, 'UI调整')
            logger.info(f" 配置已更新到数据库: model_type = {model_type}")

            # 重新初始化AI服务
            logger.info("开始重新初始化AI服务...")
            self._reload_ai_service()

            # 清除预测缓存，确保使用新模型
            if self.ai_prediction_service:
                logger.info("清除AI预测缓存...")
                self.ai_prediction_service.clear_cache()
                logger.info("缓存已清除")
            else:
                logger.warning("AI预测服务不可用，无法清除缓存")

            # 不再自动触发预测，只更新配置
            logger.info("模型配置已更新，用户需手动点击预测按钮")

            logger.info(f" 模型类型已更新为: {model_type} (显示名称: {display_name})")

        except Exception as e:
            logger.error(f" 更新模型类型配置失败: {e}")
            logger.error(traceback.format_exc())

    def _auto_trigger_prediction_on_model_change(self):
        """在模型改变时自动触发预测"""
        logger.info("=== _auto_trigger_prediction_on_model_change 开始 ===")

        try:
            # 检查是否满足自动预测的条件
            has_kdata = hasattr(self, 'current_kdata') and self.current_kdata is not None
            has_ai_service = hasattr(self, 'ai_prediction_service') and self.ai_prediction_service is not None

            logger.info(f" 自动预测条件检查:")
            logger.info(f"    has_kdata: {has_kdata}")
            logger.info(f"    has_ai_service: {has_ai_service}")

            if has_kdata:
                logger.info(f"    K线数据长度: {len(self.current_kdata)}")

            if has_ai_service:
                logger.info(f"    AI服务实例: {type(self.ai_prediction_service).__name__}")

            if has_kdata and has_ai_service:
                logger.info("条件满足，模型类型已改变，自动触发新预测...")

                # 异步执行预测，避免阻塞UI
                from PyQt5.QtCore import QTimer
                logger.info("[TIME] 设置100ms后执行自动预测...")
                QTimer.singleShot(100, self._execute_auto_prediction)
            else:
                logger.warning("无法自动触发预测：缺少必要条件")

        except Exception as e:
            logger.error(f" 自动触发预测失败: {e}")
            logger.error(traceback.format_exc())

    def _execute_auto_prediction(self):
        """执行自动预测"""
        logger.info("=== _execute_auto_prediction 开始执行 ===")

        try:
            logger.info("开始执行自动预测...")

            # 检查当前状态
            logger.info(f" 当前状态检查:")
            logger.info(f"    current_kdata存在: {hasattr(self, 'current_kdata') and self.current_kdata is not None}")
            logger.info(f"    ai_prediction_service存在: {hasattr(self, 'ai_prediction_service') and self.ai_prediction_service is not None}")
            logger.info(f"    last_analysis_results存在: {hasattr(self, 'last_analysis_results') and self.last_analysis_results is not None}")

            # 直接调用现有的AI预测方法，它会处理所有必要的检查和异步执行
            logger.info("调用 self.ai_prediction()...")
            self.ai_prediction()

            logger.info("自动预测已触发")

        except Exception as e:
            logger.error(f" 执行自动预测失败: {e}")
            logger.error(traceback.format_exc())

    def _reload_ai_service(self):
        """重新加载AI预测服务配置（用于模型切换后重新初始化）"""
        logger.info("=== _reload_ai_service 开始 ===")

        try:
            from core.containers import get_service_container
            from core.services.ai_prediction_service import AIPredictionService

            service_container = get_service_container()
            logger.info(f" 获取到服务容器: {type(service_container).__name__}")

            logger.info("正在解析AI预测服务...")
            self.ai_prediction_service = service_container.resolve(AIPredictionService)

            logger.info(f" AI服务实例信息:")
            logger.info(f"    实例ID: {id(self.ai_prediction_service)}")
            logger.info(f"    当前模型配置: {self.ai_prediction_service.model_config if self.ai_prediction_service else 'N/A'}")

            if self.ai_prediction_service:
                logger.info("强制重新加载AI服务配置...")
                self.ai_prediction_service.reload_config()
                logger.info("AI预测服务已重新初始化")

                current_model_type = self.ai_prediction_service.model_config.get('model_type', 'N/A')
                logger.info(f" AI服务中的模型类型: {current_model_type}")
            else:
                logger.warning("AI预测服务初始化失败")

        except Exception as e:
            logger.error(f" 重新加载AI预测服务失败: {e}")
            logger.error(traceback.format_exc())
            self.ai_prediction_service = None

    def _on_confidence_threshold_changed(self, value):
        """评分阈值变更处理"""
        try:
            config_manager = get_ai_config_manager()

            # 更新数据库中的配置
            model_config = config_manager.get_config('model_config') or {}
            model_config['confidence_threshold'] = value
            config_manager.update_config('model_config', model_config, 'UI调整')

            logger.info(f"评分阈值已更新为: {value}")

        except Exception as e:
            logger.error(f"更新评分阈值配置失败: {e}")

    def start_backtest(self):
        """开始回测 - 增强版"""
        try:
            logger.info("开始历史回测...")

            # 第一步：验证K线数据
            if not hasattr(self, 'current_kdata') or self.current_kdata is None or self.current_kdata.empty:
                QMessageBox.warning(self, "警告", "请先加载有效的K线数据")
                return

            logger.info("K线数据验证通过")

            # 第二步：检查分析结果
            patterns = []

            # 优先使用已保存的分析结果
            if hasattr(self, 'analysis_results') and self.analysis_results:
                patterns = self.analysis_results.get('patterns', [])
                logger.info(f"使用已保存的分析结果，形态数量: {len(patterns)}")

            # 如果没有保存的结果，尝试从表格获取
            if not patterns and hasattr(self, 'patterns_table'):
                patterns = self._extract_patterns_from_table()
                logger.info(f"从表格提取形态数据，数量: {len(patterns)}")

            # 如果仍然没有形态，执行快速分析
            if not patterns:
                logger.info("没有找到形态数据，执行快速形态分析...")
                quick_patterns = self._quick_pattern_analysis()
                if quick_patterns:
                    patterns = quick_patterns
                    # 保存分析结果
                    self.analysis_results = {'patterns': patterns}
                    logger.info(f"快速分析完成，形态数量: {len(patterns)}")

            # 验证形态数据
            if not patterns:
                QMessageBox.warning(self, "警告", "未发现任何形态，无法进行回测\n\n建议：\n1. 先执行专业扫描或一键分析\n2. 确保数据质量良好\n3. 调整灵敏度参数")
                return

            logger.info(f" 形态数据准备完成，将回测 {len(patterns)} 个形态")

            # 第三步：获取回测参数
            backtest_period = self.backtest_period.value() if hasattr(self, 'backtest_period') else 90

            # 第四步：显示进度
            if hasattr(self, 'progress_bar'):
                self.progress_bar.setVisible(True)
                self.progress_bar.setValue(0)
            if hasattr(self, 'status_label'):
                self.status_label.setText("正在初始化回测...")

            logger.info(f"开始形态回测，周期: {backtest_period}天，形态数量: {len(patterns)}")

            # 第五步：尝试使用专业回测引擎 - 异步执行
            try:
                from backtest.unified_backtest_engine import UnifiedBacktestEngine, BacktestLevel
                from PyQt5.QtCore import QThread, pyqtSignal, QMutex, QMutexLocker
                from concurrent.futures import ThreadPoolExecutor

                # 创建异步回测工作线程
                class BacktestWorker(QThread):
                    """异步回测工作线程"""
                    backtest_completed = pyqtSignal(dict)
                    backtest_progress = pyqtSignal(int, str)
                    backtest_error = pyqtSignal(str)

                    def __init__(self, patterns, backtest_period, parent=None):
                        super().__init__(parent)
                        self.patterns = patterns
                        self.backtest_period = backtest_period
                        self._mutex = QMutex()

                    def run(self):
                        """运行异步回测"""
                        try:
                            with QMutexLocker(self._mutex):
                                self.backtest_progress.emit(10, "正在初始化回测引擎...")

                                # 创建回测引擎
                                engine = UnifiedBacktestEngine(backtest_level=BacktestLevel.PROFESSIONAL)

                                self.backtest_progress.emit(20, "正在生成交易信号...")

                                # 基于形态生成交易信号
                                backtest_data = self.parent()._generate_pattern_signals(self.patterns, self.backtest_period)

                                if backtest_data is None or backtest_data.empty:
                                    raise ValueError("无法生成有效的回测数据")

                                self.backtest_progress.emit(50, "正在执行回测计算...")

                                # 运行回测
                                backtest_results = engine.run_backtest(
                                    data=backtest_data,
                                    signal_col='signal',
                                    price_col='close',
                                    initial_capital=100000,  # 10万初始资金
                                    position_size=0.8,      # 80%仓位
                                    commission_pct=0.0003,  # 万三手续费
                                    slippage_pct=0.001      # 0.1%滑点
                                )

                                self.backtest_progress.emit(90, "正在生成回测报告...")

                                # 发送结果
                                self.backtest_completed.emit(backtest_results)

                        except Exception as e:
                            self.backtest_error.emit(str(e))

                # 检查并清理旧的回测线程
                if hasattr(self, '_backtest_worker') and self._backtest_worker is not None:
                    if self._backtest_worker.isRunning():
                        logger.warning("检测到正在运行的回测线程，正在停止...")
                        self._backtest_worker.quit()
                        self._backtest_worker.wait(3000)  # 等待最多3秒
                    self._backtest_worker.deleteLater()

                # 创建并启动工作线程
                self._backtest_worker = BacktestWorker(patterns, backtest_period, self)
                self._backtest_worker.backtest_completed.connect(self._on_backtest_completed)
                self._backtest_worker.backtest_progress.connect(self._on_backtest_progress)
                self._backtest_worker.backtest_error.connect(self._on_backtest_error)

                # 更新进度
                if hasattr(self, 'progress_bar'):
                    self.progress_bar.setValue(5)
                    self.progress_bar.setVisible(True)
                if hasattr(self, 'status_label'):
                    self.status_label.setText("正在启动异步回测...")

                # 启动异步回测
                self._backtest_worker.start()
                logger.info("异步回测已启动")

            except ImportError as e:
                logger.warning(f"专业回测引擎不可用，使用简化回测: {e}")
                # 使用简化回测方法
                self._run_simplified_backtest(patterns, backtest_period)

            except Exception as e:
                logger.warning(f"专业回测失败，降级到简化回测: {e}")
                self._run_simplified_backtest(patterns, backtest_period)

        except Exception as e:
            # 隐藏进度条
            if hasattr(self, 'progress_bar'):
                self.progress_bar.setVisible(False)
            if hasattr(self, 'status_label'):
                self.status_label.setText("回测失败")

            show_user_error(self, "回测错误", e, context='回测执行失败:')

    def _generate_pattern_signals(self, patterns, period_days):
        """基于形态识别结果生成交易信号"""
        try:
            # 检查是否有K线数据
            if not hasattr(self, 'current_kdata') or self.current_kdata is None or self.current_kdata.empty:
                logger.warning("没有K线数据，使用模拟数据")
                return self._generate_mock_data(period_days)

            # 使用现有的K线数据
            data = self.current_kdata.copy()

            # 限制回测期间
            if len(data) > period_days:
                data = data.tail(period_days)

            # 初始化信号列
            data['signal'] = 0

            # 保存原始数据的索引，用于索引映射
            original_indices = self.current_kdata.index.tolist()
            truncated_indices = data.index.tolist()

            # 创建索引映射：原始索引 -> 截断后索引
            index_mapping = {orig_idx: trunc_idx for trunc_idx, orig_idx in enumerate(truncated_indices)}

            # 基于形态生成信号
            for pattern in patterns:
                try:
                    signal_type = pattern.get('signal_type', 'neutral')
                    confidence = _pattern_score(pattern)
                    pattern_index = pattern.get('index', 0)

                    # 只有高评分的形态才生成信号
                    if confidence < 0.6:
                        continue

                    # 使用索引映射找到在截断数据中的位置
                    if pattern_index not in index_mapping:
                        continue

                    mapped_index = index_mapping[pattern_index]
                    if not (0 <= mapped_index < len(data)):
                        continue

                    # 根据形态类型生成信号
                    if signal_type in ['bullish', 'buy'] and confidence > 0.7:
                        # 买入信号 - 在形态位置设置
                        data.iloc[mapped_index, data.columns.get_loc('signal')] = 1

                    elif signal_type in ['bearish', 'sell'] and confidence > 0.7:
                        # 卖出信号
                        data.iloc[mapped_index, data.columns.get_loc('signal')] = -1

                except Exception as e:
                    logger.warning(f"处理形态信号失败: {e}")
                    continue

            return data

        except Exception as e:
            logger.error(f"生成形态信号失败: {e}")
            return self._generate_mock_data(period_days)

    def _generate_mock_data(self, period_days):
        """数据不可用时的占位方法，返回空DataFrame而非假数据"""
        logger.warning(
            f"形态分析: 无法获取真实K线数据（周期={period_days}天），"
            f"返回空数据。请检查数据源配置。"
        )
        return pd.DataFrame(columns=['open', 'high', 'low', 'close', 'volume', 'signal'])

    def _run_simplified_backtest(self, patterns, period_days):
        """简化版回测（当专业回测引擎不可用时，返回错误提示而非假数据）"""
        logger.warning(
            f"形态分析: 专业回测引擎不可用，无法执行回测。"
            f"检测到 {len(patterns)} 个形态，回测周期 {period_days} 天。"
            f"请确保回测引擎和数据源配置正确。"
        )
        try:
            if hasattr(self, 'status_label'):
                self.status_label.setText("回测引擎不可用，无法执行回测分析")
            if hasattr(self, 'progress_bar'):
                self.progress_bar.setVisible(False)

            from PyQt5.QtWidgets import QMessageBox
            QMessageBox.warning(
                self,
                "回测引擎不可用",
                "专业回测引擎当前不可用，无法执行形态分析回测。\n\n"
                "请检查：\n"
                "1. 数据源是否已正确配置\n"
                "2. 回测引擎模块是否正常加载\n"
                "3. 网络连接是否正常\n\n"
                "修复后请重新运行形态分析。"
            )
        except Exception as e:
            logger.error(f"简化回测错误提示失败: {e}")

    def _display_backtest_results(self, results):
        """显示专业回测结果"""
        try:
            if not results or 'backtest_result' not in results:
                return

            result_text = ""
            backtest_result = results['backtest_result']
            risk_metrics = results.get('risk_metrics', {})
            pattern_analysis = results.get('pattern_analysis', {})
            
            # 回测基础信息
            total_days = len(backtest_result) if hasattr(backtest_result, '__len__') else 0
            
            # 收益指标
            total_return = None
            if 'total_return' in backtest_result.columns and not backtest_result['total_return'].empty:
                total_return = backtest_result['total_return'].iloc[-1]
            
            # 风险指标
            max_drawdown = risk_metrics.get('max_drawdown')
            volatility = risk_metrics.get('volatility')
            
            # 风险调整收益
            sharpe_ratio = risk_metrics.get('sharpe_ratio')
            sortino_ratio = risk_metrics.get('sortino_ratio')
            calmar_ratio = risk_metrics.get('calmar_ratio')
            
            # 交易统计
            win_rate = risk_metrics.get('win_rate')
            total_trades = risk_metrics.get('total_trades', 0)
            winning_trades = risk_metrics.get('winning_trades', 0)
            losing_trades = risk_metrics.get('losing_trades', 0)
            profit_factor = risk_metrics.get('profit_factor')
            avg_win = risk_metrics.get('avg_win')
            avg_loss = risk_metrics.get('avg_loss')
            
            # Alpha/Beta
            alpha = risk_metrics.get('alpha')
            beta = risk_metrics.get('beta')
            
            # 形态分析
            pattern_count = pattern_analysis.get('pattern_count', 0)
            total_signals = pattern_analysis.get('total_signals', 0)
            successful_signals = pattern_analysis.get('successful_signals')
            pattern_success_rate = pattern_analysis.get('success_rate')
            
            def _fmt(v, spec):
                return format(v, spec) if isinstance(v, (int, float)) else '未评估'
            # 构建专业回测结果文本
            result_text = f"""━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
形态分析专业回测报告
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

回测信息
   回测引擎: 形态分析专业引擎
   计算时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}
   回测期间: {total_days} 个交易日
   分析形态: {pattern_count} 个
   有效信号: {total_signals} 个
   成功信号: {successful_signals if successful_signals is not None else '未评估'} 个

📈 收益指标
   总收益率: {_fmt(total_return, '+.2%')}
   年化收益率: {_fmt(total_return * 365 / total_days, '+.2%') if isinstance(total_return,(int,float)) and total_days else '未评估'} (估算)

📉 风险指标
   波动率: {_fmt(volatility, '.2%')}
   最大回撤: {_fmt(max_drawdown, '.2%')}
   
风险调整收益
   夏普比率: {_fmt(sharpe_ratio, '.3f')}
   Sortino比率: {_fmt(sortino_ratio, '.3f')}
   Calmar比率: {_fmt(calmar_ratio, '.3f')}

交易统计
   总交易次数: {total_trades}次
   盈利交易: {winning_trades}次
   亏损交易: {losing_trades}次
   胜率: {_fmt(win_rate, '.1%')}
   盈亏比: {_fmt(profit_factor, '.2f')}

形态效果
   形态成功率: {_fmt(pattern_success_rate, '.1%')}
   平均盈利: {_fmt(avg_win, '.2f')}
   平均亏损: {_fmt(avg_loss, '.2f')}

基准表现
   Alpha: {_fmt(alpha, '.3f')}
   Beta: {_fmt(beta, '.3f')}

专业回测完成 | 生成时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"""

            # 显示结果
            if hasattr(self, 'backtest_text'):
                self.backtest_text.setPlainText(result_text)
            else:
                QMessageBox.information(self, "专业回测结果", result_text)

            logger.info("形态分析专业回测结果显示完成")

        except Exception as e:
            logger.error(f"显示回测结果失败: {e}")
            # 降级到简单显示
            if hasattr(self, 'backtest_text'):
                self.backtest_text.setPlainText("回测结果展示失败，请查看日志")
            else:
                QMessageBox.warning(self, "警告", "回测结果展示失败")

    def _display_simplified_results(self, results):
        """显示简化回测结果"""
        try:
            result_text = "=== 形态分析回测报告（简化版） ===\n\n"
            result_text += f"回测时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
            result_text += f"分析形态数量: {results['pattern_count']}\n"
            result_text += f"回测周期: {results['period_days']} 天\n\n"
            result_text += "=== 回测结果 ===\n"
            result_text += f"总收益率: {results['total_return']:.2%}\n"
            result_text += f"最大回撤: {results['max_drawdown']:.2%}\n"
            result_text += f"夏普比率: {results['sharpe_ratio']:.2f}\n"
            result_text += f"胜率: {results['win_rate']:.2%}\n"
            result_text += f"交易次数: {results['total_trades']}\n\n"
            result_text += "注意: 这是基于形态分析的模拟回测结果，仅供参考。\n"

            # 显示结果
            if hasattr(self, 'backtest_text'):
                self.backtest_text.setPlainText(result_text)
            else:
                QMessageBox.information(self, "回测结果", result_text)

            logger.info("简化回测结果显示完成")

        except Exception as e:
            logger.error(f"显示简化回测结果失败: {e}")

    def _create_statistics_tab(self):
        """创建统计分析标签页"""
        widget = QWidget()
        layout = QVBoxLayout(widget)

        # 统计图表区域
        self.stats_text = QTextEdit()
        self.stats_text.setReadOnly(True)
        layout.addWidget(self.stats_text)

        return widget

    def _create_backtest_tab(self):
        """创建历史回测标签页"""
        widget = QWidget()
        layout = QVBoxLayout(widget)

        # 回测结果
        self.backtest_text = QTextEdit()
        self.backtest_text.setReadOnly(True)
        layout.addWidget(self.backtest_text)

        # 回测配置
        config_group = QGroupBox("回测配置")
        config_layout = QFormLayout(config_group)

        self.backtest_period = QSpinBox()
        self.backtest_period.setRange(30, 365)
        self.backtest_period.setValue(90)
        config_layout.addRow("回测周期(天):", self.backtest_period)

        backtest_btn = QPushButton("开始回测")
        backtest_btn.clicked.connect(self.start_backtest)
        config_layout.addRow(backtest_btn)

        layout.addWidget(config_group)
        return widget

    def _create_incremental_features_tab(self) -> QWidget:
        """增量特征面板"""
        widget = QWidget()
        layout = QVBoxLayout(widget)
        self.incremental_features_table = QTableWidget(0, 2)
        self.incremental_features_table.setHorizontalHeaderLabels(["特征", "数值"])
        self.incremental_features_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        layout.addWidget(self.incremental_features_table)

        hint_label = QLabel("当增量模型参与预测后，将实时展示对应特征向量")
        layout.addWidget(hint_label)
        return widget

    def _create_status_bar(self, layout):
        """创建结果状态栏 - 使用统一响应式约束"""
        self.status_frame = QFrame()
        self.status_frame.setFrameStyle(QFrame.StyledPanel)
        status_layout = QHBoxLayout(self.status_frame)

        self.status_label = QLabel("就绪")
        self.progress_bar = QProgressBar()
        self.progress_bar.setVisible(False)

        status_layout.addWidget(self.status_label)
        status_layout.addStretch()
        status_layout.addWidget(self.progress_bar)

        layout.addWidget(self.status_frame)

    def _populate_pattern_tree(self):
        """从数据库动态填充形态树"""
        self.pattern_tree.clear()
        categories = self.pattern_manager.get_categories()

        for category_name in categories:
            category_item = QTreeWidgetItem([category_name])  # 直接使用中文名
            category_item.setData(0, Qt.UserRole, category_name)
            category_item.setFlags(category_item.flags() | Qt.ItemIsUserCheckable)
            category_item.setCheckState(0, Qt.Unchecked)

            patterns = self.pattern_manager.get_pattern_configs(category=category_name)
            for pattern_config in patterns:
                pattern_item = QTreeWidgetItem([f"{pattern_config.name} ({pattern_config.success_rate:.1%})" if isinstance(pattern_config.success_rate,(int,float)) else f"{pattern_config.name} (未统计)"])
                pattern_item.setData(0, Qt.UserRole, pattern_config.english_name)
                pattern_item.setFlags(pattern_item.flags() | Qt.ItemIsUserCheckable)
                pattern_item.setCheckState(0, Qt.Unchecked)
                category_item.addChild(pattern_item)

            self.pattern_tree.addTopLevelItem(category_item)

        self.pattern_tree.expandAll()
        self.pattern_tree.itemChanged.connect(self._handle_item_changed)

    def _handle_item_changed(self, item, column):
        """处理QTreeWidget中item的勾选状态变化，实现父子节点联动

        修复：添加信号阻塞机制防止无限递归调用
        """
        if column == 0:
            # 临时断开信号连接，防止递归触发
            self.pattern_tree.itemChanged.disconnect(self._handle_item_changed)

            try:
                # 1. 如果是父节点被勾选/取消
                if item.childCount() > 0:
                    state = item.checkState(0)
                    # 遍历所有子节点，设置和父节点一样的状态
                    for i in range(item.childCount()):
                        child = item.child(i)
                        child.setCheckState(0, state)

                # 2. 如果是子节点被勾选/取消
                else:
                    parent = item.parent()
                    if parent:
                        # 检查所有兄弟节点的状态
                        checked_children = 0
                        for i in range(parent.childCount()):
                            if parent.child(i).checkState(0) == Qt.Checked:
                                checked_children += 1

                        # 根据子节点的勾选情况，更新父节点的状态
                        if checked_children == 0:
                            parent.setCheckState(0, Qt.Unchecked)
                        elif checked_children == parent.childCount():
                            parent.setCheckState(0, Qt.Checked)
                        else:
                            parent.setCheckState(0, Qt.PartiallyChecked)

            finally:
                # 重新连接信号
                self.pattern_tree.itemChanged.connect(self._handle_item_changed)

    def _get_selected_patterns(self) -> List[str]:
        """从形态树中获取所有被勾选的形态的英文名"""
        selected_patterns = []
        iterator = QTreeWidgetItemIterator(self.pattern_tree)
        while iterator.value():
            item = iterator.value()
            # 我们只关心子节点（具体的形态），并且它需要被勾选
            if item.childCount() == 0 and item.checkState(0) == Qt.Checked:
                # 从 item 的 UserRole 中获取英文名
                pattern_english_name = item.data(0, Qt.UserRole)
                if pattern_english_name:
                    selected_patterns.append(pattern_english_name)
            iterator += 1
        return selected_patterns

    def _next_analysis_generation(self):
        self._analysis_generation = getattr(self, '_analysis_generation', 0) + 1
        return self._analysis_generation

    def _is_current_generation(self):
        sender = self.sender()
        gen = getattr(sender, 'generation', None) if sender is not None else None
        return gen is None or gen == getattr(self, '_analysis_generation', None)

    @staticmethod
    def _disconnect_thread(thread):
        for sig_name in ('progress_updated', 'analysis_completed',
                         'error_occurred', 'pattern_stats_ready'):
            sig = getattr(thread, sig_name, None)
            if sig is not None:
                try:
                    sig.disconnect()
                except Exception:
                    pass

    def one_click_analysis(self):
        """一键分析 - 性能优化版（带线程安全检查）"""
        try:
            # 检查是否有正在运行的分析线程
            if hasattr(self, 'analysis_thread') and self.analysis_thread is not None:
                if self.analysis_thread.isRunning():
                    logger.info("[一键分析] 检测到正在运行的分析任务，正在取消...")
                    self._disconnect_thread(self.analysis_thread)
                    self.analysis_thread.cancel()
                    self.analysis_thread.wait(2000)
                    if self.analysis_thread.isRunning():
                        logger.warning("[一键分析] 旧线程未能及时停止，强制终止")
                        self.analysis_thread.requestInterruption()
                        self.analysis_thread.quit()
                        self.analysis_thread.wait(5000)

            # 显示进度条
            self.progress_bar.setVisible(True)
            self.progress_bar.setValue(0)
            self.status_label.setText("正在初始化分析...")

            # 检查数据有效性
            if not hasattr(self, 'kdata') or self.kdata is None or len(self.kdata) == 0:
                if not hasattr(self, 'current_kdata') or self.current_kdata is None or len(self.current_kdata) == 0:
                    QMessageBox.warning(self, "警告", "请先选择股票数据")
                    self.progress_bar.setVisible(False)
                    return
                else:
                    # 使用current_kdata作为备用
                    self.kdata = self.current_kdata

            # 获取分析参数
            slider_value = self.sensitivity_slider.value()
            logger.info(f"[DEBUG] 滑块值: {slider_value}")
            sensitivity = slider_value / 100.0
            confidence_threshold = self.min_confidence.value()
            enable_ml = self.enable_ml_cb.isChecked()
            enable_alerts = self.enable_alerts_cb.isChecked()
            enable_historical = self.historical_analysis_cb.isChecked()

            # 获取筛选参数
            filters = {
                'min_confidence': self.min_confidence.value(),
                'max_confidence': self.max_confidence.value(),
                'min_success_rate': self.min_success.value(),
                'max_success_rate': self.max_success.value(),
                'risk_level': self.risk_combo.currentText()
            }
            logger.info(f"[DEBUG] 筛选参数: min_conf={filters['min_confidence']}, min_success={filters['min_success_rate']}")

            # 从UI收集用户勾选的形态
            selected_patterns = self._get_selected_patterns()
            logger.info(f"从UI收集到 {len(selected_patterns)} 个待识别形态: {selected_patterns}")

            if not selected_patterns:
                QMessageBox.warning(self, "提示", "请至少在'形态分类'列表中选择一种要分析的形态。")
                self.progress_bar.setVisible(False)
                return

            # 启动异步分析 - 传递min_confidence值给sensitivity参数（线程内部使用）
            self.analysis_thread = AnalysisThread(
                kdata=self.kdata.copy(),
                sensitivity=confidence_threshold,
                enable_ml=enable_ml,
                enable_alerts=enable_alerts,
                enable_historical=enable_historical,
                config_manager=self.config_manager,
                filters=filters,
                selected_patterns=selected_patterns,
                ai_prediction_service=self.ai_prediction_service,
                prediction_days=self.prediction_days.value(),
                pattern_tab=self
            )

            self.analysis_thread.generation = self._next_analysis_generation()
            self.analysis_thread.progress_updated.connect(self.update_progress)
            self.analysis_thread.analysis_completed.connect(
                self.on_analysis_completed)
            self.analysis_thread.error_occurred.connect(self.on_analysis_error)
            # 连接线程安全的形态统计信号
            self.analysis_thread.pattern_stats_ready.connect(self.batch_process_pattern_stats)

            # 开始分析
            self.analysis_thread.start()
            logger.info("[一键分析] 分析线程已启动")

        except Exception as e:
            self.progress_bar.setVisible(False)
            show_user_error(self, "错误", e, context='启动分析失败:', level='critical')
            logger.error(f"[PatternAnalysisTabPro] 一键分析失败: {e}")

    def update_progress(self, value, message):
        if not self._is_current_generation():
            return
        self.progress_bar.setValue(value)
        self.status_label.setText(message)

    def _clear_patterns_table_placeholder(self, text):
        # 失败/无结果时清旧表, 禁止上一轮形态冒充本次结果
        if hasattr(self, 'patterns_table'):
            self.patterns_table.setRowCount(1)
            _ph = QTableWidgetItem(text)
            _ph.setData(Qt.UserRole, {'placeholder': True})
            self.patterns_table.setItem(0, 0, _ph)
            for col in range(1, self.patterns_table.columnCount()):
                self.patterns_table.setItem(0, col, QTableWidgetItem(""))

    def on_analysis_completed(self, results):
        if not self._is_current_generation():
            logger.info("丢弃旧代分析结果")
            return

        # 保存分析结果供回测使用
        self.analysis_results = results if isinstance(results, dict) else {'patterns': []}
        if 'patterns' not in self.analysis_results:
            self.analysis_results['patterns'] = []

        # 同时保存到last_analysis_results供AI预测使用
        self.last_analysis_results = self.analysis_results

        logger.info(f" 已保存分析结果，形态数量: {len(self.analysis_results.get('patterns', []))}")
        try:
            logger.info(f" 收到分析结果: {type(results)}")

            # 隐藏进度条
            if hasattr(self, 'progress_bar'):
                self.progress_bar.setVisible(False)
            # 如果有错误，显示错误信息(先查error,不先报完成)
            if isinstance(results, dict) and results.get('error'):
                self._clear_patterns_table_placeholder("分析失败，无结果")
                if hasattr(self, 'status_label'):
                    self.status_label.setText("分析失败")
                logger.error(f" 分析错误: {results['error']}")
                from PyQt5.QtWidgets import QMessageBox
                QMessageBox.critical(self, "分析错误", results['error'])
                return

            if hasattr(self, 'status_label'):
                self.status_label.setText("分析完成")
            # 确保主线程更新UI
            from PyQt5.QtWidgets import QApplication
            QApplication.processEvents()

            # 更新各项结果显示
            logger.info("开始更新结果显示...")
            self._update_results_display(results)

            # 发送形态检测信号
            if isinstance(results, dict) and results.get('patterns'):
                logger.info(f" 发送形态检测信号，包含 {len(results['patterns'])} 个形态")
                self.pattern_detected.emit(results)

            # 显示完成消息
            pattern_count = 0
            if isinstance(results, dict):
                pattern_count = len(results.get('patterns', []))
            elif isinstance(results, list):
                pattern_count = len(results)

            completion_msg = f"完成! 检测到 {pattern_count} 个形态"
            if hasattr(self, 'status_label'):
                self.status_label.setText(completion_msg)

            logger.info(f" 分析完成: {completion_msg}")

        except Exception as e:
            logger.error(f" 处理分析结果失败: {e}")
            logger.error(traceback.format_exc())

            show_user_error(self, "错误", e, context='处理分析结果失败:', level='critical')

    def on_analysis_error(self, error_message):
        if not self._is_current_generation():
            return
        self._clear_patterns_table_placeholder("分析失败，无结果")
        self.progress_bar.setVisible(False)
        self.status_label.setText("分析失败")
        QMessageBox.critical(self, "分析错误", error_message)

    def _comprehensive_analysis(self):
        """综合分析"""
        try:
            results = {
                'patterns': [],
                'predictions': {},
                'statistics': {},
                'alerts': []
            }

            # 1. 形态识别
            patterns = self._detect_all_patterns()
            if _is_pattern_error(patterns):
                results['error'] = patterns[0]['error']
                results['degraded'] = True
                patterns = []
            results['patterns'] = patterns

            # 2. AI预测
            if self.enable_ml_cb.isChecked():
                predictions = self._generate_ml_predictions()
                results['predictions'] = predictions

            # 3. 统计分析
            stats = self._calculate_statistics(patterns)
            results['statistics'] = stats

            # 4. 生成预警
            if self.enable_alerts_cb.isChecked():
                alerts = self._generate_alerts(patterns)
                results['alerts'] = alerts

            return results

        except Exception as e:
            logger.error(f"[PatternAnalysisTabPro] 综合分析失败: {e}")
            return {'error': str(e)}

    def _detect_all_patterns(self):
        """检测所有形态 - 仅使用真实算法"""
        try:
            logger.info("使用真实形态识别算法...")

            if hasattr(self, 'current_kdata') and self.current_kdata is not None and not self.current_kdata.empty:
                real_patterns = self._detect_patterns_with_real_algorithm()
                if _is_pattern_error(real_patterns):
                    self.last_pattern_error = real_patterns[0]['error']
                    return real_patterns
                self.last_pattern_error = None
                if real_patterns:
                    logger.info(f"真实算法检测到 {len(real_patterns)} 个形态")
                    return real_patterns
                else:
                    logger.warning("真实算法未检测到任何形态，返回空结果")
                    return []
            else:
                logger.error("无有效K线数据，无法进行形态识别")
                self.last_pattern_error = 'no_kdata'
                return _pattern_error_result('no_kdata')

        except Exception as e:
            logger.error(f"形态检测失败: {e}")
            logger.error(traceback.format_exc())
            self.last_pattern_error = str(e)
            return _pattern_error_result(e)

    def _detect_patterns_with_real_algorithm(self):
        """使用真实的形态识别算法 - 专业扫描版本（深度扫描）"""
        try:

            # 创建真实的形态识别器
            recognizer = EnhancedPatternRecognizer(debug_mode=True)

            # 获取灵敏度参数
            slider_value = self.sensitivity_slider.value() if hasattr(self, 'sensitivity_slider') else 70
            sensitivity = slider_value / 100.0
            confidence_threshold = self.min_confidence.value()

            logger.info(f" 专业扫描模式：执行深度形态识别，评分阈值: {confidence_threshold}")

            #  专业扫描特点：
            # 1. 使用智能采样优化大数据量
            # 2. 识别所有形态类型，不受用户选择限制
            # 3. 使用较低的评分阈值，发现更多潜在形态
            # 4. 多轮扫描，确保不遗漏任何重要形态

            # 智能采样：数据量超过阈值时使用采样
            # 采用尾随采样策略，保留最近的连续数据完整性
            kdata_full = self.current_kdata
            total_len = len(kdata_full)
            
            # 尾随采样：只取最后2000根K线，保留连续数据完整性
            max_sample_size = 2000
            
            if total_len <= max_sample_size:
                kdata_sample = kdata_full
                logger.info(f" 专业扫描：数据量 {total_len} <= {max_sample_size}，使用全部数据")
            else:
                # 尾随采样策略：保留最近2000根K线
                # 优点：保留完整连续数据，不破坏多根K线形态（如三白兵、三黑鸦）
                kdata_sample = kdata_full.tail(max_sample_size)
                logger.info(f" 专业扫描：原始 {total_len} 根K线，尾随采样 {max_sample_size} 根K线")

            # 完整形态识别，不限制类型
            raw_patterns = recognizer.identify_patterns(
                kdata_sample,
                confidence_threshold=confidence_threshold,
                pattern_types=None  # 专业扫描识别所有类型，不受用户选择限制
            )

            logger.info(f" 完整分析：处理 {len(kdata_sample)} 根K线，检测所有形态类型")

            # 转换为统一格式
            processed_patterns = []
            for pattern in raw_patterns:
                if hasattr(pattern, 'to_dict'):
                    pattern_dict = pattern.to_dict()
                else:
                    pattern_dict = pattern

                # 确保有必要的字段
                processed_pattern = {
                    'name': pattern_dict.get('pattern_name', pattern_dict.get('name', pattern_dict.get('type', '未知形态'))),
                    'category': pattern_dict.get('pattern_category', pattern_dict.get('category', '未分类')),
                    'confidence': None, 'score': _pattern_score(pattern_dict),
                    'success_rate': pattern_dict.get('success_rate'),  # 无实测保持None,不编造0.7
                    'risk_level': pattern_dict.get('risk_level', 'medium'),
                    'signal_type': pattern_dict.get('signal', pattern_dict.get('signal_type', 'neutral')),
                    'start_date': pattern_dict.get('datetime', self._get_pattern_start_date()),
                    'end_date': self._get_pattern_end_date(),
                    'price_change': self._calculate_price_change(),
                    'target_price': self._calculate_target_price(pattern_dict.get('pattern_name', ''), pattern_dict.get('signal')),
                    'recommendation': self._get_recommendation(pattern_dict.get('pattern_name', ''), _pattern_score(pattern_dict)),
                    'real_data': _kdata_real_data(kdata_full)[0],
                    'real_data_source': _kdata_real_data(kdata_full)[1],
                    'analysis_type': 'professional',  # 专业扫描标识
                    'scan_mode': 'deep',  # 深度扫描模式
                    'start_index': pattern_dict.get('start_index'),
                    'end_index': pattern_dict.get('end_index'),
                    'index': pattern_dict.get('index'),
                    'price': pattern_dict.get('price'),
                }
                processed_patterns.append(processed_pattern)

            # confidence 恒 None(未校准),按 score 排序;坏 score 按0
            processed_patterns.sort(key=lambda x: _pattern_score(x), reverse=True)

            # 返回所有处理后的形态，保持数据完整性
            logger.info(f" 专业扫描算法处理完成，返回 {len(processed_patterns)} 个形态（深度扫描结果）")
            return processed_patterns

        except ImportError as e:
            logger.error(f" 无法导入形态识别器: {e}")
            self.last_pattern_error = str(e)
            return _pattern_error_result(e)
        except Exception as e:
            logger.error(f" 真实形态识别失败: {e}")
            logger.error(traceback.format_exc())
            self.last_pattern_error = str(e)
            return _pattern_error_result(e)

    def _generate_simulated_patterns_as_fallback(self):
        logger.warning("形态识别依赖真实数据源，当前无法生成真实形态。返回空结果。")
        return []

    def _calculate_pattern_confidence(self, pattern_name, info, sensitivity):
        """计算形态置信度"""
        base_confidence = info.get('success_rate')
        import math as _m
        if isinstance(base_confidence,bool) or not isinstance(base_confidence,(int,float)) or not _m.isfinite(base_confidence) or not (0 <= base_confidence <= 1):
            return None  # 无实测成功率不编造0.5置信度
        if isinstance(sensitivity,bool) or not isinstance(sensitivity,(int,float)) or not _m.isfinite(sensitivity) or not (0 <= sensitivity <= 1):
            return None
        adjusted_confidence = base_confidence * (0.5 + sensitivity * 0.5)
        success_factor = base_confidence
        final_confidence = adjusted_confidence * (0.7 + success_factor * 0.3)

        return min(final_confidence, 1.0) if _m.isfinite(final_confidence) else None

    def _generate_ml_predictions(self, patterns: List[Dict] = None) -> Dict:
        """生成机器学习预测"""
        logger.info("=== _generate_ml_predictions 开始 ===")
        self._update_incremental_features_panel(None)

        try:
            # 检查AI预测服务是否可用
            if self.ai_prediction_service and self.current_kdata is not None:
                # 如果没有传入patterns参数，则从last_analysis_results获取
                if not patterns:
                    if hasattr(self, 'last_analysis_results') and self.last_analysis_results:
                        patterns = self.last_analysis_results.get('patterns', [])
                        logger.info(f" 从 last_analysis_results 获取到 {len(patterns)} 个形态")
                    else:
                        patterns = []
                        logger.info("没有 last_analysis_results，使用空形态列表")

                logger.info(f" 正在使用 {len(patterns)} 个形态进行AI预测")
                logger.info(f" K线数据长度: {len(self.current_kdata)}")
                logger.info(f" AI服务实例ID: {id(self.ai_prediction_service)}")

                # 使用AI预测服务进行形态预测
                logger.info("调用 AI服务的 predict_patterns 方法...")
                pattern_prediction = self.ai_prediction_service.predict_patterns(
                    self.current_kdata, patterns
                )
                logger.info(f" 形态预测结果: {pattern_prediction}")

                # 获取趋势预测
                logger.info("调用 AI服务的 predict_trend 方法...")
                trend_prediction = self.ai_prediction_service.predict_trend(
                    self.current_kdata, self.prediction_days.value()
                )
                logger.info(f" 趋势预测结果: {trend_prediction}")

                # 获取价格预测
                logger.info("调用 AI服务的 predict_price 方法...")
                price_prediction = self.ai_prediction_service.predict_price(
                    self.current_kdata, self.prediction_days.value()
                )
                logger.info(f" 价格预测结果: {price_prediction}")

                # 合并预测结果
                _subs = [pattern_prediction, trend_prediction, price_prediction]
                _degraded = any(isinstance(x, dict) and (x.get('degraded') or x.get('insufficient_data')) for x in _subs)
                predictions = {
                    'direction': pattern_prediction.get('direction'),
                    'degraded': _degraded,
                    'insufficient_data': any(isinstance(x, dict) and x.get('insufficient_data') for x in _subs),
                    'fallback_reason': '子预测降级/数据不足,方向与目标价未知' if _degraded else '',
                    'confidence': None, 'score': _pattern_score(pattern_prediction),
                    'model_type': pattern_prediction.get('model_type', 'N/A'),
                    'model_path': pattern_prediction.get('model_path', 'N/A'),
                    'prediction_horizon': self.prediction_days.value(),
                    'pattern_prediction': pattern_prediction,
                    'trend_prediction': trend_prediction,
                    'price_prediction': price_prediction,
                    'ai_model_used': __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(pattern_prediction.get('real_model_used')),
                    'confidence_calibrated': pattern_prediction.get('confidence_calibrated', False),
                    'timestamp': datetime.now().isoformat()
                }

                # 导入并使用中文显示名称
                try:
                    from core.services.ai_prediction_service import get_model_display_name
                    model_display_name = get_model_display_name(predictions['model_type'])
                    predictions['model_display_name'] = model_display_name
                except (ImportError, NameError) as e:
                    logger.warning(f"无法导入 get_model_display_name: {e}")
                    predictions['model_display_name'] = predictions['model_type']

                logger.info(f" ML预测合并完成:")
                logger.info(f"    最终方向: {predictions['direction']}")
                logger.info(f"    最终置信度: {predictions['confidence']}")
                logger.info(f"    使用模型: {predictions.get('model_display_name', predictions['model_type'])}")
                logger.info(f"    模型路径: {predictions['model_path']}")

                self._update_incremental_features_panel(
                    pattern_prediction.get('feature_vector') or predictions.get('feature_vector')
                )
                if hasattr(self.ai_prediction_service, '_model_metadata'):
                    predictions['model_metadata'] = self.ai_prediction_service._model_metadata.get('pattern', {})

                return predictions

            else:
                error_msg = []
                if not self.ai_prediction_service:
                    error_msg.append("AI预测服务不可用")
                if self.current_kdata is None:
                    error_msg.append("当前K线数据为空")

                logger.error(f" AI预测条件不满足: {', '.join(error_msg)}")
                return {
                    'direction': '数据不足',
                    'confidence': 0,
                    'model_type': 'error',
                    'ai_model_used': False,
                    'error': ', '.join(error_msg)
                }

        except Exception as e:
            logger.error(f" 生成ML预测失败: {e}")
            logger.error(traceback.format_exc())
            return {
                'direction': '预测失败',
                'confidence': 0,
                'model_type': 'error',
                'ai_model_used': False,
                'error': str(e)
            }

    def _update_incremental_features_panel(self, feature_vector: Optional[List[float]]):
        """更新增量特征面板"""
        if not self.incremental_features_table:
            return
        self.incremental_features_table.setRowCount(0)
        if not feature_vector:
            return
        for idx, value in enumerate(feature_vector):
            row = self.incremental_features_table.rowCount()
            self.incremental_features_table.insertRow(row)
            name = self.incremental_feature_names[idx] if idx < len(self.incremental_feature_names) else f"feature_{idx}"
            self.incremental_features_table.setItem(row, 0, QTableWidgetItem(name))
            self.incremental_features_table.setItem(row, 1, QTableWidgetItem(f"{value:.6f}"))

    def _generate_fallback_predictions(self):
        """生成后备预测结果"""
        try:
            # 基于简单技术分析的后备预测
            if self.current_kdata is None or len(self.current_kdata) < 10:
                _unk = {'direction': None, 'degraded': True, 'insufficient_data': True,
                        'confidence': None, 'score': None}
                return {
                    'model_type': '规则模型',
                    'prediction_horizon': self.prediction_days.value() if hasattr(self, 'prediction_days') else 5,
                    'confidence': None, 'score': None, 'confidence_calibrated': False,
                    'direction': None, 'degraded': True, 'insufficient_data': True,
                    'target_range': {'low': None, 'high': None},
                    'pattern_prediction': dict(_unk),
                    'trend_prediction': dict(_unk),
                    'price_prediction': {**_unk, 'current_price': None,
                                         'target_low': None, 'target_high': None},
                    'ai_model_used': False,
                    'fallback_reason': 'K线数据不足'
                }

            # 简单的技术分析预测
            close_prices = self.current_kdata['close'].values
            current_price = close_prices[-1]
            _ma5v = np.mean(close_prices[-5:]) if len(close_prices) >= 5 else current_price
            _ma10v = np.mean(close_prices[-10:]) if len(close_prices) >= 10 else current_price
            if not all(np.isfinite([current_price, _ma5v, _ma10v])) or current_price <= 0:
                _unk = {'direction': None, 'degraded': True, 'insufficient_data': True,
                        'confidence': None, 'score': None}
                return {
                    'model_type': '规则模型', 'direction': None,
                    'degraded': True, 'insufficient_data': True,
                    'confidence': None, 'score': None, 'confidence_calibrated': False,
                    'target_range': {'low': None, 'high': None},
                    'pattern_prediction': dict(_unk),
                    'trend_prediction': dict(_unk),
                    'price_prediction': {**_unk, 'current_price': None,
                                         'target_low': None, 'target_high': None},
                    'ai_model_used': False,
                    'fallback_reason': '价格/均线非有限,不得包装成震荡判断'}

            # 计算移动平均线
            ma5 = np.mean(close_prices[-5:]) if len(close_prices) >= 5 else current_price
            ma10 = np.mean(close_prices[-10:]) if len(close_prices) >= 10 else current_price

            # 基于均线判断趋势
            if current_price > ma5 > ma10:
                direction = '上涨'
                confidence = 0.65
                target_low = None
                target_high = None
            elif current_price < ma5 < ma10:
                direction = '下跌'
                confidence = 0.65
                target_low = None
                target_high = None
            else:
                direction = '震荡'
                confidence = 0.5
                target_low = None
                target_high = None

            # 构造后备预测结果
            predictions = {
                'model_type': self.model_combo.currentText() + ' (后备模式)' if hasattr(self, 'model_combo') else '规则模型',
                'prediction_horizon': self.prediction_days.value() if hasattr(self, 'prediction_days') else 5,
                'confidence': None, 'score': float(confidence), 'confidence_calibrated': False,
                'direction': direction,
                'degraded': True,
                'fallback_reason': '规则后备:目标区间未评估',
                'target_range': {
                    'low': target_low,
                    'high': target_high
                },
                'pattern_prediction': {
                    'direction': direction,
                    'confidence': None, 'score': float(confidence),
                    'model_type': 'rule_based'
                },
                'trend_prediction': {
                    'direction': direction,
                    'confidence': None, 'score': float(confidence),
                    'model_type': 'rule_based'
                },
                'price_prediction': {
                    'direction': direction,
                    'confidence': None, 'score': float(confidence),
                    'confidence_calibrated': False,
                    'current_price': current_price,
                    'target_low': target_low,
                    'target_high': target_high,
                    'model_type': 'rule_based'
                },
                'ai_model_used': False,
                'fallback_reason': 'AI服务不可用，使用技术分析规则'
            }

            logger.info(f"后备预测完成: {direction}, 未校准评分: {confidence:.2f}")
            return predictions

        except Exception as e:
            logger.error(f"后备预测失败: {e}")
            # 最基本的后备结果
            _unk = {'direction': None, 'degraded': True, 'insufficient_data': True,
                    'confidence': None, 'score': None}
            return {
                'model_type': '基础模型',
                'prediction_horizon': 5,
                'confidence': None, 'score': None, 'confidence_calibrated': False,
                'direction': None, 'degraded': True, 'insufficient_data': True,
                'target_range': {'low': None, 'high': None},
                'pattern_prediction': dict(_unk),
                'trend_prediction': dict(_unk),
                'price_prediction': {**_unk, 'target_low': None, 'target_high': None},
                'ai_model_used': False,
                'fallback_reason': '预测生成失败'
            }

    def _calculate_statistics(self, patterns):
        """计算统计信息"""
        if not patterns:
            return {}

        # R252-G4: 统一输出 avg_confidence/pattern_types/high_confidence_count,
        # 并对缺失 success_rate/risk_level/category 采用防御式访问
        confidences = [_pattern_score(p) for p in patterns]
        success_rates = [p['success_rate'] for p in patterns if isinstance(p.get('success_rate'), (int, float))]
        high_confidence_count = len(
            [p for p in patterns if _pattern_score(p) >= 0.8])

        # 形态类型分布 (优先 pattern_name，兼容 category/pattern_category)
        pattern_types = {}
        for pattern in patterns:
            ptype = (pattern.get('pattern_name')
                     or pattern.get('category')
                     or pattern.get('pattern_category')
                     or '未知')
            pattern_types[ptype] = pattern_types.get(ptype, 0) + 1

        # 风险分布 / 类型分布 (兼容键，防御式访问)
        risk_distribution = {}
        category_distribution = {}
        for pattern in patterns:
            risk = pattern.get('risk_level') or 'unknown'
            risk_distribution[risk] = risk_distribution.get(risk, 0) + 1
            category = (pattern.get('category')
                        or pattern.get('pattern_category')
                        or '未分类')
            category_distribution[category] = category_distribution.get(
                category, 0) + 1

        return {
            'total_patterns': len(patterns),
            'avg_confidence': float(np.mean(confidences)) if confidences else None,
            'avg_success_rate': float(np.mean(success_rates)) if success_rates else None,
            'high_confidence_count': high_confidence_count,
            'pattern_types': pattern_types,
            'risk_distribution': risk_distribution,
            'category_distribution': category_distribution
        }

    def _generate_alerts(self, patterns):
        """生成预警信息"""
        try:
            alerts = []

            for pattern in patterns:
                confidence = _pattern_score(pattern)
                success_rate = pattern.get('success_rate')
                signal_type = pattern.get('signal_type', 'neutral')

                # 高评分预警
                if confidence > 0.8 and success_rate is not None and success_rate > 0.7:
                    alert = {
                        'type': 'high_confidence',
                        'level': 'high',
                        'pattern': pattern.get('name', 'Unknown'),
                        'message': f" 检测到高评分形态: {pattern.get('name', 'Unknown')}",
                        'details': f"未校准评分: {confidence:.3f}, 成功率: {success_rate:.1%}",
                        'signal': signal_type,
                        'recommendation': pattern.get('recommendation', '谨慎操作'),
                        'timestamp': datetime.now().isoformat(),
                        'priority': 1
                    }
                    alerts.append(alert)

                # 强烈信号预警
                elif confidence > 0.7 and signal_type in ['bullish', 'bearish']:
                    alert = {
                        'type': 'strong_signal',
                        'level': 'medium',
                        'pattern': pattern.get('name', 'Unknown'),
                        'message': f" 检测到强烈{'买入' if signal_type == 'bullish' else '卖出'}信号: {pattern.get('name', 'Unknown')}",
                        'details': f"未校准评分: {confidence:.3f}, 信号: {signal_type}",
                        'signal': signal_type,
                        'recommendation': pattern.get('recommendation', '关注市场'),
                        'timestamp': datetime.now().isoformat(),
                        'priority': 2
                    }
                    alerts.append(alert)

                # 风险预警
                elif pattern.get('risk_level') == 'high' or (confidence > 0.6 and success_rate is not None and success_rate < 0.4):
                    alert = {
                        'type': 'risk_warning',
                        'level': 'warning',
                        'pattern': pattern.get('name', 'Unknown'),
                        'message': f" 风险预警: {pattern.get('name', 'Unknown')}",
                        'details': f"风险等级: {pattern.get('risk_level', 'unknown')}, 成功率较低",
                        'signal': signal_type,
                        'recommendation': '谨慎操作，控制仓位',
                        'timestamp': datetime.now().isoformat(),
                        'priority': 3
                    }
                    alerts.append(alert)

            # 按优先级排序
            alerts.sort(key=lambda x: x['priority'])

            # 生成综合预警摘要
            if alerts:
                high_alerts = [a for a in alerts if a['level'] == 'high']
                medium_alerts = [a for a in alerts if a['level'] == 'medium']
                warning_alerts = [a for a in alerts if a['level'] == 'warning']

                summary = {
                    'type': 'summary',
                    'level': 'info',
                    'message': f" 预警汇总: {len(high_alerts)}个高级预警, {len(medium_alerts)}个中级预警, {len(warning_alerts)}个风险预警",
                    'high_count': len(high_alerts),
                    'medium_count': len(medium_alerts),
                    'warning_count': len(warning_alerts),
                    'total_patterns': len(patterns),
                    'timestamp': datetime.now().isoformat(),
                    'priority': 0
                }
                alerts.insert(0, summary)

            return alerts

        except Exception as e:
            logger.error(f"预警生成失败: {e}")
            return []

    def _get_pattern_start_date(self):
        """获取形态开始日期"""
        if hasattr(self.current_kdata, 'index') and len(self.current_kdata) > 10:
            return str(self.current_kdata.index[-10])[:10]
        return (datetime.now() - timedelta(days=10)).strftime('%Y-%m-%d')

    def _get_pattern_end_date(self):
        """获取形态结束日期"""
        if hasattr(self.current_kdata, 'index') and len(self.current_kdata) > 0:
            return str(self.current_kdata.index[-1])[:10]
        return datetime.now().strftime('%Y-%m-%d')

    def _calculate_price_change(self):
        """计算价格变化"""
        kdata = None
        if hasattr(self, 'pattern_tab') and self.pattern_tab is not None and hasattr(self.pattern_tab, 'current_kdata') and self.pattern_tab.current_kdata is not None:
            kdata = self.pattern_tab.current_kdata
        
        if kdata is None and hasattr(self, 'current_kdata') and self.current_kdata is not None:
            kdata = self.current_kdata
        if kdata is None and hasattr(self, 'kdata') and self.kdata is not None:
            kdata = self.kdata
        
        if kdata is not None and hasattr(kdata, 'close') and len(kdata) > 10:
            start_price = kdata['close'].iloc[-10]
            end_price = kdata['close'].iloc[-1]
            return f"{((end_price - start_price) / start_price * 100):+.2f}%"
        return "+0.00%"

    def _calculate_target_price(self, pattern_name, signal=None):
        """计算目标价位 - ATR动态计算版本"""
        kdata = None
        if hasattr(self, 'pattern_tab') and self.pattern_tab is not None and hasattr(self.pattern_tab, 'current_kdata') and self.pattern_tab.current_kdata is not None:
            kdata = self.pattern_tab.current_kdata
        
        if kdata is None and hasattr(self, 'current_kdata') and self.current_kdata is not None:
            kdata = self.current_kdata
        if kdata is None and hasattr(self, 'kdata') and self.kdata is not None:
            kdata = self.kdata
        
        if kdata is not None and hasattr(kdata, 'close') and len(kdata) > 0:
            current_price = kdata['close'].iloc[-1]
            
            atr_multiplier = 2.0
            atr_period = 14
            target = current_price
            
            if len(kdata) >= atr_period:
                high = kdata['high'].values
                low = kdata['low'].values
                close = kdata['close'].values
                
                tr = np.maximum(
                    high[1:] - low[1:],
                    np.maximum(
                        np.abs(high[1:] - close[:-1]),
                        np.abs(low[1:] - close[:-1])
                    )
                )
                atr = np.mean(tr[-atr_period:])
                
                if atr > 0:
                    if signal is not None:
                        if signal == 'buy' or signal == 'bullish':
                            target = current_price + atr * atr_multiplier
                        elif signal == 'sell' or signal == 'bearish':
                            target = current_price - atr * atr_multiplier
                        else:
                            target = current_price
                    else:
                        pattern_lower = pattern_name.lower()
                        if any(kw in pattern_lower for kw in ['顶', '上吊', '射击', '黄昏', '乌云']):
                            target = current_price - atr * atr_multiplier
                        elif any(kw in pattern_lower for kw in ['底', '锤子', '启明', '刺透', '吞没']):
                            target = current_price + atr * atr_multiplier
                        elif any(kw in pattern_lower for kw in ['旗', '楔']):
                            target = current_price + atr * 1.5
                        elif '三角' in pattern_lower:
                            target = current_price + atr * 3.0
                        else:
                            target = current_price + atr * atr_multiplier
            
            return f"{target:.2f}"
        return "N/A"

    def _get_recommendation(self, pattern_name, confidence):
        """获取操作建议"""
        pattern_lower = pattern_name.lower()
        if confidence > 0.8:
            if any(kw in pattern_lower for kw in ['顶', '上吊', '射击', '黄昏', '乌云']):
                return "强烈建议卖出"
            elif any(kw in pattern_lower for kw in ['底', '锤子', '启明', '刺透', '吞没']):
                return "强烈建议买入"
            else:
                return "密切关注"
        elif confidence > 0.6:
            return "谨慎操作"
        else:
            return "继续观察"

    def batch_process_pattern_stats(self, patterns: List[Dict], kdata) -> None:
        if not self._is_current_generation():
            return
        if not patterns:
            return
        
        try:
            from analysis.pattern_manager import PatternManager
            pattern_manager = PatternManager.get_instance()  # 使用单例模式
            
            records_to_insert = []
            
            for pattern in patterns:
                pattern_name = pattern.get('pattern_name', '')
                stock_code = pattern.get('stock_code', 'UNKNOWN')
                signal_type = pattern.get('signal', 'neutral')
                confidence = _pattern_score(pattern)
                index = pattern.get('index', 0)
                price = pattern.get('price', 0.0)
                
                trigger_date = None
                future_price = None
                if kdata is not None and index < len(kdata):
                    try:
                        if hasattr(kdata.index, 'strftime'):
                            trigger_date = kdata.index[index].strftime('%Y-%m-%d')
                            future_index = index + 5
                            if future_index < len(kdata):
                                future_price = float(kdata['close'].iloc[future_index])
                        elif isinstance(kdata.index[index], str):
                            trigger_date = str(kdata.index[index])[:10]
                            future_index = index + 5
                            if future_index < len(kdata):
                                future_price = float(kdata['close'].iloc[future_index])
                    except Exception:
                        pass
                
                if trigger_date:
                    records_to_insert.append({
                        'pattern_type': pattern_name,
                        'stock_code': stock_code,
                        'signal_type': signal_type,
                        'confidence': confidence,
                        'trigger_date': trigger_date,
                        'trigger_price': price,
                        'future_price': future_price
                    })
            
            unique_patterns = list(set([p.get('pattern_name', '') for p in patterns if p.get('pattern_name')]))
            pattern_stats = {}
            for pattern_name in unique_patterns:
                try:
                    effectiveness = pattern_manager.get_pattern_effectiveness(pattern_name, days=90)
                    if effectiveness.get('total_signals', 0) > 0:  # 真0%成功率也是证据,不丢弃
                        pattern_stats[pattern_name] = effectiveness
                except Exception:
                    pass
            
            for pattern in patterns:
                pattern_name = pattern.get('pattern_name', '')
                if pattern_name in pattern_stats:
                    effectiveness = pattern_stats[pattern_name]
                    historical_success_rate = effectiveness.get('success_rate', 0) / 100.0
                    pattern['success_rate'] = historical_success_rate
                    pattern['success_rate_source'] = 'historical'
                    pattern['historical_stats'] = effectiveness
            
            for record in records_to_insert:
                try:
                    pattern_manager.record_pattern_result(**record)
                except Exception as e:
                    logger.debug(f"记录形态结果失败: {e}")
            
            try:
                pattern_manager.cleanup_old_records(days=90, min_samples=20)
            except Exception as e:
                logger.debug(f"自动清理历史数据失败: {e}")
            
            QTimer.singleShot(100, self._async_settle_pattern_results)
                    
            logger.debug(f"批量处理完成：查询{len(unique_patterns)}个形态统计，记录{len(records_to_insert)}条数据")
            
        except Exception as e:
            logger.debug(f"批量处理历史数据失败（不影响主流程）: {e}")

    def _async_settle_pattern_results(self):
        """异步结算待处理结果"""
        try:
            from analysis.pattern_manager import PatternManager
            pattern_manager = PatternManager.get_instance()
            result = pattern_manager.settle_pending_results(days=5, max_settle=500)
            if result.get('settled_count', 0) > 0:
                logger.info(f"异步结算完成: 成功{result['settled_count']}条")
        except Exception as e:
            logger.debug(f"异步结算失败: {e}")

    def _connect_main_chart_signals(self):
        """连接主图显示信号"""
        try:
            # 连接形态检测信号到主图
            if hasattr(self, 'pattern_detected'):
                # 确保信号能传递到主窗口或图表组件
                if hasattr(self, 'parent_widget') and self.parent_widget:
                    # 通过父组件传递信号
                    self.pattern_detected.connect(
                        lambda results: self._emit_to_main_chart(results)
                    )
                    logger.info("已连接主图显示信号")

        except Exception as e:
            logger.error(f"连接主图信号失败: {e}")

    def _emit_to_main_chart(self, results):
        """发送信号到主图"""
        try:
            if isinstance(results, dict) and 'patterns' in results:
                patterns = results['patterns']

                # 格式化为主图需要的格式
                chart_patterns = []
                for pattern in patterns:
                    chart_pattern = {
                        'name': pattern.get('name', ''),
                        'type': pattern.get('category', ''),
                        'confidence': None, 'score': _pattern_score(pattern),
                        'start_index': pattern.get('start_index'),
                        'end_index': pattern.get('end_index'),
                        'coordinates': pattern.get('coordinates', []),
                        'signal_type': pattern.get('signal_type', 'neutral'),
                        'datetime': pattern.get('datetime'),
                        'price': pattern.get('price')
                    }
                    chart_patterns.append(chart_pattern)

                # 发送到主图（通过事件总线或直接信号）
                if hasattr(self, 'parent_widget') and hasattr(self.parent_widget, 'pattern_chart_update'):
                    self.parent_widget.pattern_chart_update.emit(chart_patterns)

                logger.info(f" 已发送 {len(chart_patterns)} 个形态到主图")

        except Exception as e:
            logger.error(f"发送主图信号失败: {e}")

    def ai_prediction(self):
        """AI预测"""
        logger.info("=== ai_prediction UI方法开始 ===")

        if not self.validate_kdata_with_warning():
            logger.warning("K线数据验证失败，退出AI预测")
            return

        logger.info("K线数据验证通过，开始AI预测...")
        logger.info(f" 当前AI服务状态: {self.ai_prediction_service is not None}")

        if self.ai_prediction_service:
            logger.info(f" AI服务中的模型类型: {self.ai_prediction_service.model_config.get('model_type', 'N/A')}")

        self.show_loading("AI正在分析预测...")
        logger.info("启动异步分析线程...")
        self.run_analysis_async(self._ai_prediction_async)

    def _ai_prediction_async(self):
        """异步AI预测"""
        logger.info("=== _ai_prediction_async 异步方法开始 ===")

        try:
            logger.info("调用 _generate_ml_predictions...")
            predictions = self._generate_ml_predictions()
            logger.info(f" 预测生成完成，结果: {predictions}")
            return {'predictions': predictions}
        except Exception as e:
            logger.error(f" 异步AI预测失败: {e}")
            logger.error(traceback.format_exc())
            return {'error': str(e)}

    def professional_scan(self):
        """专业扫描 - 线程优化版"""
        try:
            logger.info("开始专业扫描...")

            if not self.validate_kdata_with_warning():
                logger.warning("数据验证失败，取消专业扫描")
                return

            logger.info("数据验证通过")

            if hasattr(self, 'professional_scan_thread') and self.professional_scan_thread.isRunning():
                self._disconnect_thread(self.professional_scan_thread)
                self.professional_scan_thread.cancel()
                self.professional_scan_thread.wait(1000)
                if self.professional_scan_thread.isRunning():
                    logger.warning("旧专业扫描线程未停止,新任务仍启动但旧信号已断开+generation隔离")

            if hasattr(self, 'progress_bar'):
                self.progress_bar.setVisible(True)
                self.progress_bar.setValue(0)
            if hasattr(self, 'status_label'):
                self.status_label.setText("准备专业扫描...")

            self.professional_scan_thread = ProfessionalScanThread(self)
            self.professional_scan_thread.generation = self._next_analysis_generation()
            self.professional_scan_thread.progress_updated.connect(self.update_progress)
            self.professional_scan_thread.analysis_completed.connect(self.on_analysis_completed)
            self.professional_scan_thread.error_occurred.connect(self.on_analysis_error)
            # 连接线程安全的形态统计信号
            self.professional_scan_thread.pattern_stats_ready.connect(self.batch_process_pattern_stats)

            self.professional_scan_thread.start()
            logger.info("已启动专业扫描线程")

        except Exception as e:
            logger.error(f" 专业扫描启动失败: {e}")
            logger.error(traceback.format_exc())

            if hasattr(self, 'progress_bar'):
                self.progress_bar.setVisible(False)

            show_user_error(self, "错误", e, context='专业扫描启动失败:', level='critical')

    def show_pattern_statistics(self):
        """显示形态统计分析对话框"""
        dialog = QDialog(self)
        dialog.setWindowTitle("形态统计分析")
        dialog.setModal(True)
        dialog.resize(900, 650)

        layout = QVBoxLayout(dialog)

        header_label = QLabel("📊 形态历史数据统计分析")
        header_label.setStyleSheet("font-size: 14px; font-weight: bold; padding: 5px;")
        layout.addWidget(header_label)

        time_range_label = QLabel("统计范围: 最近90天 | 数据来源: 历史形态识别记录")
        time_range_label.setStyleSheet("color: #666; padding: 3px;")
        layout.addWidget(time_range_label)

        loading_label = QLabel("正在加载数据...")
        loading_label.setAlignment(Qt.AlignCenter)
        layout.addWidget(loading_label)
        QApplication.processEvents()

        try:
            from analysis.pattern_manager import PatternManager
            pattern_manager = PatternManager.get_instance()

            summary = pattern_manager.get_training_data_summary(days=90)
            logger.info(f"形态统计数据: {summary}")

            layout.removeWidget(loading_label)
            loading_label.deleteLater()

            info_group = QGroupBox("数据概览")
            info_layout = QHBoxLayout(info_group)
            avg_conf_val = summary.get('average_confidence', 0)
            avg_conf_display = f"{avg_conf_val * 100:.1f}%" if avg_conf_val <= 1.0 else f"{avg_conf_val:.1f}%"
            pending = summary.get('pending_records', 0)
            info_layout.addWidget(QLabel(f"📈 总记录数: {summary.get('total_records', 0)}"))
            info_layout.addWidget(QLabel(f"📊 有效记录: {summary.get('valid_records', 0)}"))
            info_layout.addWidget(QLabel(f"⏳ 待结算: {pending}"))
            info_layout.addWidget(QLabel(f"📉 平均未校准评分: {avg_conf_display}"))
            info_layout.addWidget(QLabel(f"✅ 可用于训练: {summary.get('valid_for_training', 0)} 种形态"))
            layout.addWidget(info_group)

            signal_dist = summary.get('signal_distribution', {})
            if signal_dist:
                signal_group = QGroupBox("📊 信号类型分布")
                signal_layout = QHBoxLayout(signal_group)
                signal_layout.addWidget(QLabel(f"📈 买入: {signal_dist.get('buy', 0)}"))
                signal_layout.addWidget(QLabel(f"📉 卖出: {signal_dist.get('sell', 0)}"))
                signal_layout.addWidget(QLabel(f"➡️ 中性: {signal_dist.get('neutral', 0)}"))
                layout.addWidget(signal_group)

            return_dist = summary.get('return_distribution', {})
            if return_dist:
                return_group = QGroupBox("📈 收益率分布")
                return_layout = QHBoxLayout(return_group)
                return_layout.setSpacing(10)
                
                # 涨幅（绿色）
                up_labels = [
                    (f"🟢 涨幅>10%: {return_dist.get('涨幅>10%', 0)}", "#2e7d32"),
                    (f"🟢 涨幅 5%-10%: {return_dist.get('涨幅 5%-10%', 0)}", "#388e3c"),
                    (f"🟢 涨幅 0%-5%: {return_dist.get('涨幅 0%-5%', 0)}", "#4caf50"),
                ]
                # 跌幅（红色）
                down_labels = [
                    (f"🔴 跌幅 0%-5%: {return_dist.get('跌幅 0%-5%', 0)}", "#d32f2f"),
                    (f"🔴 跌幅 5%-10%: {return_dist.get('跌幅 5%-10%', 0)}", "#c62828"),
                    (f"🔴 跌幅>10%: {return_dist.get('跌幅>10%', 0)}", "#b71c1c"),
                ]
                
                for text, color in up_labels + down_labels:
                    label = QLabel(text)
                    label.setStyleSheet(f"color: {color}; font-weight: bold; font-size: 12px;")
                    label.setMinimumWidth(120)
                    return_layout.addWidget(label)
                
                layout.addWidget(return_group)
            else:
                logger.warning("收益率分布数据为空，不显示")

            if pending > 0:
                pending_hint = QLabel(f"💡 {pending}条记录待5天结算后变为有效，结算后即可参与统计")
                pending_hint.setStyleSheet("color: #E65100; font-size: 11px; padding: 3px;")
                layout.addWidget(pending_hint)

            hint_label = QLabel("💡 提示: 样本数≥30的形态可用于AI训练")
            hint_label.setStyleSheet("color: #666; font-size: 11px; padding: 3px;")
            layout.addWidget(hint_label)

            table_label = QLabel("形态样本分布:")
            table_label.setStyleSheet("font-weight: bold;")
            layout.addWidget(table_label)

            from datetime import datetime
            time_label = QLabel(f"数据查询时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} | 统计范围：最近 90 天")
            time_label.setStyleSheet("color: #666; font-size: 10px; padding: 3px;")
            layout.addWidget(time_label)

            table = QTableWidget()
            table.setColumnCount(4)
            table.setHorizontalHeaderLabels(["形态名称", "样本数", "可用训练", "状态"])
            table.setEditTriggers(QTableWidget.NoEditTriggers)
            table.setSelectionBehavior(QTableWidget.SelectRows)
            table.setSelectionMode(QTableWidget.SingleSelection)
            
            pattern_dist = summary.get('pattern_distribution', [])
            table.setRowCount(len(pattern_dist))
            
            for i, item in enumerate(pattern_dist):
                pattern_name = item.get('pattern', '')
                count = item.get('count', 0)
                can_train = count >= 30
                status = "✅ 可训练" if can_train else "⚠️ 不足"
                
                table.setItem(i, 0, QTableWidgetItem(pattern_name))
                table.setItem(i, 1, QTableWidgetItem(str(count)))
                table.setItem(i, 2, QTableWidgetItem("✅ 是" if can_train else "❌ 否"))
                table.setItem(i, 3, QTableWidgetItem(status))
                
                if not can_train:
                    for col in range(4):
                        item = table.item(i, col)
                        if item:
                            item.setBackground(QColor(255, 255, 200))
            
            table.resizeColumnsToContents()
            layout.addWidget(table)

            recommendations = pattern_manager.get_recommended_patterns(top_n=5)
            if recommendations:
                rec_label = QLabel("🏆 推荐形态 TOP5 (基于历史效果综合评分):")
                rec_label.setStyleSheet("font-weight: bold; margin-top: 10px;")
                layout.addWidget(rec_label)
                
                rec_table = QTableWidget()
                rec_table.setColumnCount(5)
                rec_table.setHorizontalHeaderLabels(["形态", "成功率", "平均收益", "样本数", "综合评分"])
                rec_table.setRowCount(len(recommendations))
                rec_table.setEditTriggers(QTableWidget.NoEditTriggers)
                rec_table.setSelectionBehavior(QTableWidget.SelectRows)
                rec_table.setSelectionMode(QTableWidget.SingleSelection)
                
                for i, rec in enumerate(recommendations):
                    rec_table.setItem(i, 0, QTableWidgetItem(rec.get('pattern_type', '')))
                    # 缺字段显N/A不假零(迭代109)
                    _sr, _ar, _rs = (rec.get('success_rate'), rec.get('average_return'),
                                     rec.get('recommendation_score'))
                    rec_table.setItem(i, 1, QTableWidgetItem(f"{_sr:.1f}%" if isinstance(_sr,(int,float)) else "N/A"))
                    rec_table.setItem(i, 2, QTableWidgetItem(f"{_ar:+.2f}%" if isinstance(_ar,(int,float)) else "N/A"))
                    rec_table.setItem(i, 3, QTableWidgetItem(str(rec.get('total_signals', 'N/A'))))
                    rec_table.setItem(i, 4, QTableWidgetItem(f"{_rs:.3f}" if isinstance(_rs,(int,float)) else "N/A"))
                    
                    for col in range(5):
                        item = rec_table.item(i, col)
                        if item and i == 0:
                            item.setBackground(QColor(255, 230, 230))
                
                rec_table.resizeColumnsToContents()
                layout.addWidget(rec_table)

                rec_desc = QLabel("评分规则: 成功率×50% + 归一化收益×30% + 未校准评分×20%")
                rec_desc.setStyleSheet("color: #888; font-size: 10px; padding: 3px;")
                layout.addWidget(rec_desc)

        except Exception as e:
            logger.error(f"加载统计数据失败: {e}", exc_info=True)
            from core.utils.user_error import show_user_error
            show_user_error(dialog, "错误", e,
                            context="加载统计数据失败:", level="warning")

        close_btn = QPushButton("关闭")
        close_btn.clicked.connect(dialog.accept)
        
        refresh_btn = QPushButton("🔄 刷新数据")
        refresh_btn.clicked.connect(lambda: self._refresh_statistics(dialog))
        
        btn_layout = QHBoxLayout()
        btn_layout.addStretch()
        btn_layout.addWidget(refresh_btn)
        btn_layout.addWidget(close_btn)
        layout.addLayout(btn_layout)

        dialog.exec_()

    def _refresh_statistics(self, dialog):
        """刷新统计数据"""
        from PyQt5.QtWidgets import QMessageBox
        try:
            from analysis.pattern_manager import PatternManager
            pattern_manager = PatternManager.get_instance()
            result = pattern_manager.settle_pending_results(days=5, max_settle=500)
            failed = result.get('failed_count', 0) if isinstance(result, dict) else 0
            if failed:
                QMessageBox.warning(dialog, "部分失败", f"数据已刷新，但有 {failed} 条结算失败，请查看日志后重试")
            else:
                QMessageBox.information(dialog, "成功", "数据已刷新，请重新打开形态统计分析")
            dialog.accept()
        except Exception as e:
            show_user_error(dialog, "错误", e, context='刷新失败:', level='warning')

    def _professional_scan_async(self):
        """异步专业扫描 - 修复版"""
        try:
            logger.info("执行专业扫描中...")

            # 执行深度扫描 - 性能优化版
            logger.info("开始检测所有形态...")

            # 显示进度信息
            self.status_label.setText("正在执行真实形态识别...") if hasattr(self, 'status_label') else None

            patterns = self._detect_all_patterns()
            if _is_pattern_error(patterns):
                return {'patterns': [], 'error': patterns[0]['error'],
                        'degraded': True, 'scan_type': 'professional',
                        'message': f"形态识别失败: {patterns[0]['error']}"}
            logger.info(f" 检测到 {len(patterns)} 个形态")

            # 更新进度
            self.status_label.setText("正在过滤高质量形态...") if hasattr(self, 'status_label') else None

            # 过滤高质量形态
            high_quality_patterns = [
                p for p in patterns
                if _pattern_score(p) > 0.7 and isinstance(p.get('success_rate'),(int,float)) and p['success_rate'] > 0.6
            ]

            logger.info(f" 过滤出 {len(high_quality_patterns)} 个高质量形态")

            # 如果没有高质量形态，返回所有形态但增加提示
            if not high_quality_patterns and patterns:
                logger.warning("未发现高质量形态，返回所有检测到的形态")
                result = {
                    'patterns': patterns,
                    'scan_type': 'professional',
                    'quality_filter': 'all',
                    'message': '未发现高质量形态，显示所有检测结果'
                }
            else:
                result = {
                    'patterns': high_quality_patterns,
                    'scan_type': 'professional',
                    'quality_filter': 'high',
                    'message': f'专业扫描完成，发现{len(high_quality_patterns)}个高质量形态'
                }

            logger.info(f" 专业扫描完成: {result['message']}")
            return result

        except Exception as e:
            logger.error(f" 专业扫描执行失败: {e}")
            logger.error(traceback.format_exc())
            return {'error': str(e)}

    def _do_refresh_data(self):
        """数据刷新时的处理 - 带节流机制"""
        if not self.realtime_cb.isChecked():
            return
        
        current_time = time.time()
        
        if not hasattr(self, '_last_realtime_analysis_time'):
            self._last_realtime_analysis_time = 0
        
        min_interval = 1.0
        
        if current_time - self._last_realtime_analysis_time < min_interval:
            if not hasattr(self, '_realtime_pending_analysis'):
                self._realtime_pending_analysis = False
            
            self._realtime_pending_analysis = True
            
            if not hasattr(self, '_realtime_throttle_timer'):
                from PyQt5.QtCore import QTimer
                self._realtime_throttle_timer = QTimer(self)
                self._realtime_throttle_timer.setSingleShot(True)
                self._realtime_throttle_timer.timeout.connect(self._execute_pending_realtime_analysis)
            
            if not self._realtime_throttle_timer.isActive():
                remaining_time = int((min_interval - (current_time - self._last_realtime_analysis_time)) * 1000)
                self._realtime_throttle_timer.start(max(remaining_time, 100))
            return
        
        self._last_realtime_analysis_time = current_time
        self._realtime_pending_analysis = False
        self.one_click_analysis()
    
    def _execute_pending_realtime_analysis(self):
        """执行待处理的实时分析"""
        if hasattr(self, '_realtime_pending_analysis') and self._realtime_pending_analysis:
            if self.realtime_cb.isChecked():
                self._last_realtime_analysis_time = time.time()
                self._realtime_pending_analysis = False
                self.one_click_analysis()

    def _update_results_display(self, results):
        """更新结果显示 - 安全版"""
        try:
            # 更新形态表格 (缺patterns键=无结果, 清旧表不冒充)
            if 'patterns' not in results:
                self._clear_patterns_table_placeholder("无分析结果")
            if 'patterns' in results:
                if hasattr(self, '_update_patterns_table'):
                    self._update_patterns_table(results['patterns'])
                else:
                    logger.warning("对象没有_update_patterns_table方法")

            # 更新AI预测
            if 'predictions' in results:
                if hasattr(self, '_update_predictions_display'):
                    self._update_predictions_display(results['predictions'])
                else:
                    logger.warning("对象没有_update_predictions_display方法")

            # 更新统计信息
            if 'statistics' in results:
                if hasattr(self, '_update_statistics_display'):
                    self._update_statistics_display(results['statistics'])
                else:
                    logger.warning("对象没有_update_statistics_display方法")

            # 处理预警
            if 'alerts' in results:
                if hasattr(self, '_process_alerts'):
                    self._process_alerts(results['alerts'])
                else:
                    logger.warning("对象没有_process_alerts方法")

        except Exception as e:
            logger.error(f"更新结果显示失败: {e}")
            logger.error(traceback.format_exc())

    @pyqtSlot(list)
    def _update_patterns_table(self, patterns: List[Dict]):
        """使用识别出的形态数据更新表格 - 异步分批更新版"""
        # 新增日志，记录到达UI更新函数的形态数量
        logger.info(f"_update_patterns_table received {len(patterns)} patterns to display.")

        if not hasattr(self, 'patterns_table'):
            logger.error("形态表格尚未创建，无法更新。")
            return

        # 如果数据量大，使用异步分批更新
        if len(patterns) > 100:
            self._update_table_in_batches(patterns)
            return

        # 小数据量直接更新
        self._update_table_directly(patterns)

    def _update_table_in_batches(self, patterns: List[Dict]):
        """异步分批更新表格，避免UI卡顿"""

        self.patterns_table.setSortingEnabled(False)
        self.patterns_table.setUpdatesEnabled(False)

        try:
            # 清空表格
            self.patterns_table.setRowCount(0)
            self.patterns_table.clearContents()

            # 显示进度信息
            if hasattr(self, 'status_label'):
                self.status_label.setText(f"正在加载 {len(patterns)} 个形态...")

            # 分批处理参数
            batch_size = 50  # 每批处理50个形态
            self.pattern_batches = [patterns[i:i+batch_size] for i in range(0, len(patterns), batch_size)]
            self.current_batch_index = 0
            self.total_loaded = 0

            # 设置表格总行数
            self.patterns_table.setRowCount(len(patterns))

            # 创建定时器进行批量更新
            self.batch_timer = QTimer(self)
            self.batch_timer.timeout.connect(self._process_next_batch)
            self.batch_timer.start(10)  # 每10ms处理一批

            logger.info(f" 开始分批加载，共 {len(self.pattern_batches)} 批")

        except Exception as e:
            logger.error(f"分批更新初始化失败: {e}")
            self._update_table_directly(patterns)  # 降级到直接更新

    def _process_next_batch(self):
        """处理下一批形态数据"""
        try:
            if self.current_batch_index >= len(self.pattern_batches):
                # 所有批次处理完成
                self.batch_timer.stop()
                self.patterns_table.setUpdatesEnabled(True)
                self.patterns_table.setSortingEnabled(True)

                if hasattr(self, 'status_label'):
                    self.status_label.setText(f"完成! 共加载 {self.total_loaded} 个形态")

                logger.info(f" 分批加载完成，共 {self.total_loaded} 个形态")
                return

            # 处理当前批次
            current_batch = self.pattern_batches[self.current_batch_index]
            start_row = self.total_loaded

            for i, pattern in enumerate(current_batch):
                row = start_row + i
                self._fill_table_row(row, pattern, self.current_kdata)

            self.total_loaded += len(current_batch)
            self.current_batch_index += 1

            # 更新进度
            progress = (self.current_batch_index / len(self.pattern_batches)) * 100
            if hasattr(self, 'status_label'):
                self.status_label.setText(f"加载进度: {progress:.1f}% ({self.total_loaded}/{len(self.pattern_batches) * 50})")

            # 强制更新UI显示
            QApplication.processEvents()

        except Exception as e:
            logger.error(f"处理批次 {self.current_batch_index} 失败: {e}")
            self.batch_timer.stop()
            self._update_table_directly(self.pattern_batches[self.current_batch_index:])

    def _fill_table_row(self, row: int, pattern: Dict, kdata=None):
        if kdata is None:
            kdata = getattr(self, 'current_kdata', None)
        
        trigger_date = pattern.get('trigger_date', '')
        if not trigger_date and kdata is not None:
            # index=0 是首根K线合法位置,不得用 or 回退 start_index 串日期;
            # 仅 index 缺失(None)才回退,非法类型/越界不回退、不编日期
            index = pattern.get('index')
            if index is None:
                index = pattern.get('start_index')
            import numbers as _numbers
            _is_int = isinstance(index, _numbers.Integral) and not isinstance(index, bool)
            if _is_int and 0 <= int(index) < len(kdata):
                index = int(index)
                try:
                    if hasattr(kdata.index, 'strftime'):
                        trigger_date = kdata.index[index].strftime('%Y-%m-%d')
                    else:
                        trigger_date = str(kdata.index[index])[:10]
                except Exception:
                    pass
        pattern['trigger_date'] = trigger_date
        """填充表格行数据"""
        try:
            # 1. 形态名称 - 列0
            pattern_name = pattern.get('pattern_name', pattern.get('name', pattern.get('type', '未知形态')))
            name_item = QTableWidgetItem(str(pattern_name))
            # 存储多个数据到 Qt.UserRole，供后续渲染使用
            user_data = {
                'analysis_type': pattern.get('analysis_type', ''),
                'pattern_category': pattern.get('pattern_category', pattern.get('category', '')),
                'signal_type': pattern.get('signal_type', pattern.get('signal', 'neutral')),
                'start_index': pattern.get('start_index'),
                'end_index': pattern.get('end_index'),
                'trigger_date': pattern.get('trigger_date', ''),
            }
            name_item.setData(Qt.UserRole, user_data)
            name_item.setToolTip(f"识别日期: {pattern.get('trigger_date', '未知')}")
            self.patterns_table.setItem(row, 0, name_item)

            # 2. 类型 - 列1
            category = pattern.get('pattern_category', pattern.get('category', '未分类'))
            if hasattr(category, 'value'):
                category = category.value
            category_item = QTableWidgetItem(str(category))
            trigger_date = pattern.get('trigger_date', '')
            if trigger_date:
                category_item.setToolTip(f"识别日期: {trigger_date}")
            self.patterns_table.setItem(row, 1, category_item)

            # 3. 置信度 - 列2
            confidence = pattern.get('score')
            if not isinstance(confidence, (int, float)):
                confidence = pattern.get('confidence', pattern.get('confidence_level'))
            confidence_source = pattern.get('confidence_source', 'calculated')
            if isinstance(confidence, (int, float)):
                confidence_str = f"{confidence:.3f}"
            else:
                confidence_str = "N/A"
                confidence = 0.0
            confidence_item = QTableWidgetItem(confidence_str)
            
            if confidence < 0.5:
                confidence_item.setForeground(QBrush(QColor(128, 128, 128)))
                confidence_item.setToolTip("置信度过低,可能是误识别")
            elif confidence >= 0.8:
                confidence_item.setForeground(QBrush(QColor(255, 0, 0)))
                confidence_item.setToolTip("高评分形态")
            elif confidence >= 0.5:
                confidence_item.setForeground(QBrush(QColor(0, 0, 255)))
                confidence_item.setToolTip("中等置信度形态")
            
            if confidence_source == 'default':
                confidence_item.setToolTip("默认置信度(未经计算)")
            
            self.patterns_table.setItem(row, 2, confidence_item)

            # 4. 成功率 - 列3
            success_rate = pattern.get('success_rate')
            success_rate_source = pattern.get('success_rate_source', 'unknown')
            
            if success_rate is None or success_rate == 0:
                success_rate_str = "N/A"
                success_rate_item = QTableWidgetItem(success_rate_str)
                success_rate_item.setForeground(QBrush(QColor(128, 128, 128)))
                success_rate_item.setToolTip("暂无历史数据,无法计算成功率")
            elif isinstance(success_rate, (int, float)):
                if success_rate <= 1:
                    success_rate_str = f"{success_rate:.2%}"
                else:
                    success_rate_str = f"{success_rate}%"
                success_rate_item = QTableWidgetItem(success_rate_str)
                
                if success_rate_source == 'historical':
                    success_rate_item.setToolTip(f"基于历史数据统计(最近90天)")
                else:
                    success_rate_item.setToolTip("预设成功率(仅供参考)")
            else:
                success_rate_str = str(success_rate)
                success_rate_item = QTableWidgetItem(success_rate_str)
            
            self.patterns_table.setItem(row, 3, success_rate_item)

            # 5. 信号 - 列4
            signal = pattern.get('signal', '')
            if not signal:
                signal = pattern.get('signal_type', '')
            
            if not signal or signal == 'neutral':
                from analysis.pattern_manager import PatternManager
                pattern_name = pattern.get('pattern_name', '')
                
                try:
                    pattern_manager = PatternManager.get_instance()  # 使用单例模式
                    config = pattern_manager.get_pattern_config(pattern_name)
                    if config and hasattr(config, 'signal_type'):
                        signal = config.signal_type.value
                except Exception:
                    pass
            
            if not signal or signal == 'neutral':
                pattern_name = pattern.get('pattern_name', '')
                name_lower = pattern_name.lower()
                
                if '头肩顶' in pattern_name or 'M顶' in pattern_name or '双顶' in pattern_name or \
                   '三重顶' in pattern_name or '顶' in pattern_name or '射击' in pattern_name or \
                   '上吊' in pattern_name or '岛' in pattern_name or '扩散' in pattern_name or \
                   '下降' in pattern_name or '倒锤' in pattern_name or '黄昏' in pattern_name or \
                   '流星' in pattern_name or \
                   'head_shoulders_top' in name_lower or 'double_top' in name_lower or \
                   'm_top' in name_lower or 'triple_top' in name_lower or \
                   'expanding' in name_lower or 'falling' in name_lower:
                    signal = 'sell'
                elif '头肩底' in pattern_name or 'W底' in pattern_name or '双底' in pattern_name or \
                     '三重底' in pattern_name or '底' in pattern_name or '锤子' in pattern_name or \
                     '孕' in pattern_name or '支撑' in pattern_name or '上升' in pattern_name or \
                     '看涨' in pattern_name or '启明星' in pattern_name or \
                     'head_shoulders_bottom' in name_lower or 'double_bottom' in name_lower or \
                     'w_bottom' in name_lower or 'triple_bottom' in name_lower or \
                     'falling_wedge' in name_lower:
                    signal = 'buy'
                elif '旗形' in pattern_name or '三角旗' in pattern_name or '收敛' in pattern_name or \
                     '突破' in pattern_name or \
                     'flag' in name_lower or 'pennant' in name_lower or \
                     'rectangle' in name_lower or 'cup_and_handle' in name_lower:
                    signal = 'neutral'
            
            signal_str = "买入" if signal == "buy" else "卖出" if signal == "sell" else "中性"
            signal_item = QTableWidgetItem(signal_str)
            if signal == "buy":
                signal_item.setForeground(QBrush(QColor(255, 0, 0)))
                signal_item.setToolTip("买入信号")
            elif signal == "sell":
                signal_item.setForeground(QBrush(QColor(0, 128, 0)))
                signal_item.setToolTip("卖出信号")
            else:
                signal_item.setToolTip("中性信号,需结合其他指标判断")
            self.patterns_table.setItem(row, 4, signal_item)

            # 6. 位置 - 列5
            index = pattern.get('index')
            if index is not None:
                position_str = f"K线#{index}"
            else:
                position_str = "未知位置"
            self.patterns_table.setItem(row, 5, QTableWidgetItem(position_str))
            self.patterns_table.item(row, 5).setToolTip(f"识别日期: {trigger_date}")

            # 7. 区间 - 列6
            start_index = pattern.get('start_index')
            end_index = pattern.get('end_index')
            if start_index is not None and end_index is not None:
                range_str = f"{start_index}-{end_index}"
            else:
                range_str = "单点"
            self.patterns_table.setItem(row, 6, QTableWidgetItem(range_str))

            # 8. 价格 - 列7
            price = pattern.get('price', pattern.get('close_price', ''))
            if price:
                price_str = f"{price:.2f}" if isinstance(price, (int, float)) else str(price)
            else:
                price_str = ""
            self.patterns_table.setItem(row, 7, QTableWidgetItem(price_str))

            # 9. 目标价 - 列8
            target_price = pattern.get('target_price')
            price_val = pattern.get('price')
            signal_val = pattern.get('signal', '')
            
            # 处理目标价
            if target_price:
                if isinstance(target_price, str) and target_price not in ['N/A', '', '0.00']:
                    target_price_str = target_price
                elif isinstance(target_price, (int, float)):
                    target_price_str = f"{target_price:.2f}"
                else:
                    # 根据价格和信号计算
                    if price_val and isinstance(price_val, (int, float)) and price_val > 0:
                        if signal_val in ['buy', 'bullish']:
                            target_price_str = f"{price_val * 1.05:.2f}"
                        elif signal_val in ['sell', 'bearish']:
                            target_price_str = f"{price_val * 0.95:.2f}"
                        else:
                            target_price_str = f"{price_val:.2f}"
                    else:
                        target_price_str = "N/A"
            else:
                target_price_str = "N/A"
            self.patterns_table.setItem(row, 8, QTableWidgetItem(target_price_str))

            # 10. 建议 - 列9
            recommendation = pattern.get('recommendation', '')
            
            if not recommendation:
                signal_val = pattern.get('signal', '')
                confidence_val = _pattern_score(pattern)
                success_rate_val = pattern.get('success_rate')
                
                if signal_val in ['buy', 'bullish']:
                    if confidence_val >= 0.8 and (success_rate_val is None or success_rate_val >= 0.6):
                        recommendation = "强烈建议买入"
                    elif confidence_val >= 0.6 and (success_rate_val is None or success_rate_val >= 0.5):
                        recommendation = "建议买入"
                    elif confidence_val < 0.6:
                        recommendation = "谨慎买入(置信度低)"
                    elif success_rate_val is not None and success_rate_val < 0.5:
                        recommendation = "谨慎买入(历史成功率低)"
                    else:
                        recommendation = "建议买入"
                elif signal_val in ['sell', 'bearish']:
                    if confidence_val >= 0.8 and (success_rate_val is None or success_rate_val >= 0.6):
                        recommendation = "强烈建议卖出"
                    elif confidence_val >= 0.6 and (success_rate_val is None or success_rate_val >= 0.5):
                        recommendation = "建议卖出"
                    elif confidence_val < 0.6:
                        recommendation = "谨慎卖出(置信度低)"
                    elif success_rate_val is not None and success_rate_val < 0.5:
                        recommendation = "谨慎卖出(历史成功率低)"
                    else:
                        recommendation = "建议卖出"
                else:
                    if confidence_val < 0.5:
                        recommendation = "继续观察(置信度过低)"
                    else:
                        recommendation = "观望"
            
            recommendation_item = QTableWidgetItem(recommendation)
            
            if "强烈建议" in recommendation:
                recommendation_item.setForeground(QBrush(QColor(255, 0, 0)))
                recommendation_item.setToolTip("高评分且历史表现良好")
            elif "谨慎" in recommendation:
                recommendation_item.setForeground(QBrush(QColor(255, 165, 0)))
                recommendation_item.setToolTip("存在风险因素,需谨慎决策")
            elif "观察" in recommendation:
                recommendation_item.setForeground(QBrush(QColor(128, 128, 128)))
                recommendation_item.setToolTip("建议继续观察,暂不操作")
            
            self.patterns_table.setItem(row, 9, recommendation_item)

        except Exception as e:
            logger.error(f"填充表格行 {row} 失败: {e}")

    def _update_table_directly(self, patterns: List[Dict]):
        """直接更新表格（原有逻辑）"""
        self.patterns_table.setSortingEnabled(False)  # 关键修复：填充数据前禁用排序
        self.patterns_table.setUpdatesEnabled(False)  # 禁用UI更新以提高性能

        try:
            # 清空表格
            self.patterns_table.setRowCount(0)
            self.patterns_table.clearContents()

            # 如果没有形态，显示提示信息
            if not patterns:
                logger.warning("没有检测到形态")
                # 兼容之前的修改，如果表格不存在则不操作
                if hasattr(self, 'patterns_table'):
                    self.patterns_table.setRowCount(1)
                    _ph = QTableWidgetItem("未检测到符合条件的形态")
                    _ph.setData(Qt.UserRole, {'placeholder': True})
                    self.patterns_table.setItem(0, 0, _ph)
                    # 填充其他单元格
                    for col in range(1, self.patterns_table.columnCount()):
                        self.patterns_table.setItem(0, col, QTableWidgetItem(""))
                    return

            # 输出详细的调试信息
            logger.info(f"收到 {len(patterns)} 个形态数据")
            if patterns:
                pattern_keys = list(patterns[0].keys() if isinstance(patterns[0], dict) else [])
                logger.info(f"第一个形态数据的键: {pattern_keys}")
                logger.info(f"第一个形态数据的值: {patterns[0]}")

            # 预处理：过滤无效数据 - 增强调试版
            valid_patterns = []
            skipped_count = 0
            for i, pattern in enumerate(patterns):
                if not isinstance(pattern, dict):
                    skipped_count += 1
                    logger.warning(f"跳过非字典类型数据 #{i}: {type(pattern)}")
                    continue

                # 确保必要字段存在 - 修复字段名检查
                available_keys = list(pattern.keys()) if pattern else []
                name_keys = ['pattern_name', 'name', 'type']
                has_name_field = any(key in pattern for key in name_keys)

                if not has_name_field:
                    skipped_count += 1
                    logger.warning(f"跳过无效形态数据 #{i}（缺少名称字段）: keys={available_keys}")
                    continue

                # 这个形态有效，添加到列表
                valid_patterns.append(pattern)
                if i < 3:  # 只显示前3个的详细信息
                    logger.info(f"有效形态 #{i}: name='{pattern.get('name', pattern.get('pattern_name', pattern.get('type', 'N/A')))}', keys={available_keys}")

            logger.info(f"过滤统计: 输入{len(patterns)}个，跳过{skipped_count}个，有效{len(valid_patterns)}个")

            # 按置信度降序排序
            valid_patterns.sort(key=lambda x: x.get('score') if isinstance(x.get('score'), (int, float)) else (x.get('confidence') if isinstance(x.get('confidence'), (int, float)) else 0), reverse=True)

            logger.info(f"有效形态数: {len(valid_patterns)}（去重后）")

            # 设置表格行数
            self.patterns_table.setRowCount(len(valid_patterns))

            # 填充表格数据
            for row, pattern in enumerate(valid_patterns):
                # 1. 形态名称 - 列0
                pattern_name = pattern.get('pattern_name', pattern.get('name', pattern.get('type', '未知形态')))
                name_item = QTableWidgetItem(str(pattern_name))
                # 存储多个数据到 Qt.UserRole，供后续渲染使用
                user_data = {
                    'analysis_type': pattern.get('analysis_type', ''),
                    'pattern_category': pattern.get('pattern_category', pattern.get('category', '')),
                    'signal_type': pattern.get('signal_type', pattern.get('signal', 'neutral')),
                    'start_index': pattern.get('start_index'),
                    'end_index': pattern.get('end_index'),
                    'trigger_date': pattern.get('trigger_date', ''),
                }
                name_item.setData(Qt.UserRole, user_data)
                name_item.setToolTip(f"识别日期: {pattern.get('trigger_date', '未知')}")
                self.patterns_table.setItem(row, 0, name_item)

            # 2. 类型 - 列1
                category = pattern.get('pattern_category', pattern.get('category', '未分类'))
                if hasattr(category, 'value'):  # 如果是枚举
                    category = category.value
                category_item = QTableWidgetItem(str(category))
                trigger_date = pattern.get('trigger_date', '')
                if trigger_date:
                    category_item.setToolTip(f"识别日期: {trigger_date}")
                self.patterns_table.setItem(row, 1, category_item)

                # 3. 置信度 - 列2
                confidence = pattern.get('score')
                if not isinstance(confidence, (int, float)):
                    confidence = pattern.get('confidence', pattern.get('confidence_level'))
                if isinstance(confidence, (int, float)):
                    confidence_str = f"{confidence:.3f}"
                else:
                    confidence_str = "N/A"
                    confidence = 0.0
                confidence_item = QTableWidgetItem(confidence_str)
                # 根据置信度设置颜色
                if confidence >= 0.8:
                    confidence_item.setForeground(QBrush(QColor(255, 0, 0)))  # 高评分红色
                elif confidence >= 0.5:
                    confidence_item.setForeground(QBrush(QColor(0, 0, 255)))  # 中置信度蓝色
                self.patterns_table.setItem(row, 2, confidence_item)

                # 4. 成功率 - 列3
                success_rate = pattern.get('success_rate')
                if isinstance(success_rate, (int, float)) and not isinstance(success_rate, str):
                    success_rate_str = f"{success_rate:.2%}" if success_rate <= 1 else f"{success_rate}%"
                elif success_rate is None:
                    success_rate_str = "未统计"
                else:
                    success_rate_str = str(success_rate)
                self.patterns_table.setItem(row, 3, QTableWidgetItem(success_rate_str))

                # 5. 信号 - 列4
                # 优先使用智能信号计算器的结果，不再根据形态名称推断
                signal = pattern.get('signal', '')
                if not signal:
                    signal = pattern.get('signal_type', '')
                
                # 如果有信号原因说明，显示在tooltip中
                signal_reason = pattern.get('extra_data', {}).get('signal_reason', '')
                
                signal_str = "买入" if signal == "buy" else "卖出" if signal == "sell" else "中性"
                signal_item = QTableWidgetItem(signal_str)
                if signal == "buy":
                    signal_item.setForeground(QBrush(QColor(255, 0, 0)))  # 红色买入
                elif signal == "sell":
                    signal_item.setForeground(QBrush(QColor(0, 128, 0)))  # 绿色卖出
                
                # 设置信号原因说明
                if signal_reason:
                    signal_item.setToolTip(f"信号原因: {signal_reason}")
                else:
                    signal_item.setToolTip(f"信号类型: {signal_str}")
                
                self.patterns_table.setItem(row, 4, signal_item)

                # 6. 位置 - 列5
                index = pattern.get('index')
                if index is not None:
                    position_str = f"K线#{index}"
                else:
                    position_str = "未知位置"  # 确保没有空位置
                self.patterns_table.setItem(row, 5, QTableWidgetItem(position_str))
                self.patterns_table.item(row, 5).setToolTip(f"识别日期: {trigger_date}")

                # 7. 区间 - 列6
                start_index = pattern.get('start_index')
                end_index = pattern.get('end_index')
                if start_index is not None and end_index is not None:
                    range_str = f"{start_index}-{end_index}"
                else:
                    range_str = "单点"  # 默认值不为空
                self.patterns_table.setItem(row, 6, QTableWidgetItem(range_str))

                # 8. 价格 - 列7
                price = pattern.get('price')
                if price is not None and isinstance(price, (int, float)):
                    price_str = f"{price:.2f}"
                else:
                    price_str = "0.00"  # 确保不为空
                self.patterns_table.setItem(row, 7, QTableWidgetItem(price_str))

                # 9. 目标价 - 列8
                target_price = pattern.get('target_price')
                # 处理字符串类型的目标价
                if isinstance(target_price, str):
                    if target_price == "N/A" or target_price == "":
                        # 尝试从价格计算
                        if price is not None and isinstance(price, (int, float)):
                            if signal == "buy":
                                target_price = price * 1.05
                            elif signal == "sell":
                                target_price = price * 0.95
                            else:
                                target_price = price
                            target_price_str = f"{target_price:.2f}"
                        else:
                            target_price_str = "0.00"
                    else:
                        target_price_str = target_price
                elif target_price is None and price is not None and isinstance(price, (int, float)):
                    if signal == "buy":
                        target_price = price * 1.05
                    elif signal == "sell":
                        target_price = price * 0.95
                    else:
                        target_price = price
                    target_price_str = f"{target_price:.2f}" if target_price is not None else "0.00"
                elif target_price is not None and isinstance(target_price, (int, float)):
                    target_price_str = f"{target_price:.2f}"
                else:
                    target_price_str = "0.00"
                self.patterns_table.setItem(row, 8, QTableWidgetItem(target_price_str))

                # 10. 建议 - 列9
                recommendation = pattern.get('recommendation', '')
                if not recommendation:
                    if signal == "buy":
                        recommendation = "建议买入"
                    elif signal == "sell":
                        recommendation = "建议卖出"
                    else:
                        recommendation = "观望"
                self.patterns_table.setItem(row, 9, QTableWidgetItem(recommendation))

            # 添加表头提示
            header = self.patterns_table.horizontalHeader()
            header.setToolTip("点击表头可排序")

            # 启用排序功能
            self.patterns_table.setSortingEnabled(True)

            # 自适应列宽
            self.patterns_table.resizeColumnsToContents()

            # 确保表格为只读
            self.patterns_table.setEditTriggers(QTableWidget.NoEditTriggers)

            logger.info(f"成功更新形态表格，共 {len(valid_patterns)} 条记录")

        finally:
            self.patterns_table.setUpdatesEnabled(True)  # 完成后重新启用UI更新
            self.patterns_table.setSortingEnabled(True)  # 完成后重新启用排序

    def _on_pattern_cell_clicked(self, row, column):
        """处理形态表格点击事件"""
        try:
            # 确保点击的是有效行
            if row < 0 or row >= self.patterns_table.rowCount():
                return

            # 获取被点击行的形态名称
            pattern_name_item = self.patterns_table.item(row, 0)
            if not pattern_name_item:
                return

            clicked_pattern_name = pattern_name_item.text()
            clicked_user_data = pattern_name_item.data(Qt.UserRole)
            if isinstance(clicked_user_data, dict):
                clicked_analysis_type = clicked_user_data.get('analysis_type', '')
                # 直接从被点击行获取 start_index 和 end_index
                clicked_start_idx = clicked_user_data.get('start_index')
                clicked_end_idx = clicked_user_data.get('end_index')
            else:
                clicked_analysis_type = clicked_user_data or ''
                clicked_start_idx = None
                clicked_end_idx = None

            # 获取当前行形态的索引
            index_item = self.patterns_table.item(row, 5)  # 位置列
            if not index_item:
                return

            # 从位置字符串中解析出索引 (例如 "K线#123" -> 123)
            try:
                clicked_index = int(index_item.text().split('#')[-1])
            except (ValueError, IndexError):
                # 如果无法解析，则使用行号作为后备
                clicked_index = row

            # 筛选出所有同名的形态信号（同时匹配 name + analysis_type）
            all_patterns = []
            
            for r in range(self.patterns_table.rowCount()):
                name_item = self.patterns_table.item(r, 0)
                if name_item and name_item.text() == clicked_pattern_name:
                    # 双重筛选：同时匹配名称和算法类型
                    user_data = name_item.data(Qt.UserRole)
                    if isinstance(user_data, dict):
                        item_analysis_type = user_data.get('analysis_type', '')
                    else:
                        item_analysis_type = user_data or ''
                    
                    if clicked_analysis_type == '' or item_analysis_type == clicked_analysis_type:
                        idx_item = self.patterns_table.item(r, 5)
                        if idx_item:
                            try:
                                idx = int(idx_item.text().split('#')[-1])
                                all_patterns.append(idx)
                            except (ValueError, IndexError):
                                pass

            logger.info(f"点击了形态: {clicked_pattern_name}, 算法类型: {clicked_analysis_type}, 索引: {clicked_index}。共找到 {len(all_patterns)} 个同类信号。")

            # 构建形态详细数据，用于渲染区域背景和关键点连线
            pattern_data = {
                'start_idx': clicked_start_idx,
                'end_idx': clicked_end_idx,
                'key_points': [],
                'pattern_type': PatternStyleManager.detect_pattern_type(clicked_pattern_name) if PatternStyleManager else 'default',
                'pattern_category': clicked_user_data.get('pattern_category', None) if isinstance(clicked_user_data, dict) else None,
                'signal_type': clicked_user_data.get('signal_type', 'neutral') if isinstance(clicked_user_data, dict) else 'neutral',
            }
            
            # 如果 user_data 中没有区间信息，尝试从表格列获取（作为后备）
            if pattern_data['start_idx'] is None or pattern_data['end_idx'] is None:
                range_item = self.patterns_table.item(row, 6)
                if range_item:
                    range_str = range_item.text()
                    if '-' in range_str:
                        try:
                            parts = range_str.split('-')
                            if pattern_data['start_idx'] is None:
                                pattern_data['start_idx'] = int(parts[0])
                            if pattern_data['end_idx'] is None:
                                pattern_data['end_idx'] = int(parts[1])
                        except (ValueError, IndexError):
                            pass
            
            # 发布事件，通知主图表更新
            if hasattr(self, 'event_bus') and self.event_bus:
                display_event = PatternSignalsDisplayEvent(
                    pattern_name=clicked_pattern_name,
                    all_signal_indices=all_patterns,
                    highlighted_signal_index=clicked_index,
                    analysis_type=clicked_analysis_type,
                    pattern_data=pattern_data
                )
                self.event_bus.publish(display_event)
                logger.info(f"发布了 PatternSignalsDisplayEvent 事件: {clicked_pattern_name}, 算法类型: {clicked_analysis_type}, 信号数量: {len(all_patterns)}, pattern_data: {pattern_data}")
            else:
                logger.warning("未能发布 PatternSignalsDisplayEvent 事件，因为 event_bus 不可用。")

        except Exception as e:
            logger.error(f"处理表格点击事件失败: {e}")
            logger.error(traceback.format_exc())

    def _update_statistics_display(self, statistics):
        """更新统计信息显示"""
        try:
            if not hasattr(self, 'stats_label'):
                logger.warning("对象没有stats_label属性")
                return

            total_patterns = statistics.get('total_patterns')
            avg_confidence = statistics.get('avg_confidence')
            high_confidence_count = statistics.get('high_confidence_count', 0)
            pattern_types = statistics.get('pattern_types', {})

            # 格式化统计信息
            stats_text = f"""
统计信息: 
总形态数: {total_patterns if total_patterns is not None else '未知'} | 平均未校准评分: {f'{avg_confidence:.2f}' if avg_confidence is not None else '未评估'} | 高评分: {high_confidence_count}
"""

            if pattern_types:
                type_info = " | ".join([f"{k}: {v}" for k, v in pattern_types.items()])
                stats_text += f"\n形态类型: {type_info}"

            self.stats_label.setText(stats_text)

        except Exception as e:
            logger.error(f"更新统计显示失败: {e}")

    def _process_alerts(self, alerts):
        """处理预警信息"""
        try:
            if not alerts:
                return

            # 发射预警信号（为每个预警发射信号）
            for alert in alerts:
                if hasattr(self, 'pattern_alert'):
                    self.pattern_alert.emit(alert.get('type', 'unknown'), alert)
                    logger.debug(f"发射形态预警信号: {alert.get('type', 'unknown')}")

            # 显示预警信息
            alert_messages = []
            for alert in alerts:
                if isinstance(alert, dict):
                    message = alert.get('message', '未知预警')
                    level = alert.get('level', 'info')
                    priority = alert.get('priority', 999)

                    # 根据级别添加不同的图标
                    if level == 'high':
                        alert_messages.append(f" [高级] {message}")
                    elif level == 'medium':
                        alert_messages.append(f" [中级] {message}")
                    elif level == 'warning':
                        alert_messages.append(f" [警告] {message}")
                    else:
                        alert_messages.append(f"ℹ [信息] {message}")
                else:
                    alert_messages.append(f" {alert}")

            if alert_messages:
                # 按级别分类显示预警
                high_alerts = [msg for msg in alert_messages if '[高级]' in msg]
                medium_alerts = [msg for msg in alert_messages if '[中级]' in msg]
                warning_alerts = [msg for msg in alert_messages if '[警告]' in msg]
                info_alerts = [msg for msg in alert_messages if '[信息]' in msg]

                # 构建分级预警显示
                display_messages = []
                if high_alerts:
                    display_messages.extend(["=== 高级预警 ==="] + high_alerts + [""])
                if medium_alerts:
                    display_messages.extend(["=== 中级预警 ==="] + medium_alerts + [""])
                if warning_alerts:
                    display_messages.extend(["=== 风险警告 ==="] + warning_alerts + [""])
                if info_alerts:
                    display_messages.extend(["=== 信息提示 ==="] + info_alerts)

                QMessageBox.information(self, "形态预警", "\n".join(display_messages))
                logger.info(f"显示了 {len(alert_messages)} 个预警: {len(high_alerts)}高级, {len(medium_alerts)}中级, {len(warning_alerts)}警告, {len(info_alerts)}信息")

                # 将预警信息存储到结果显示区域（如果有的话）
                if hasattr(self, 'result_text') and self.result_text:
                    current_text = self.result_text.toPlainText()
                    alert_summary = f"\n\n{'='*50}\n形态预警汇总 ({datetime.now().strftime('%H:%M:%S')})\n{'='*50}\n"
                    alert_summary += "\n".join(display_messages)
                    self.result_text.setPlainText(current_text + alert_summary)

        except Exception as e:
            logger.error(f"处理预警失败: {e}")
            # 确保至少能发射一个错误信号
            if hasattr(self, 'pattern_alert'):
                error_alert = {
                    'type': 'error',
                    'level': 'warning',
                    'message': f"预警处理失败: {e}",
                    'timestamp': datetime.now().isoformat()
                }
                self.pattern_alert.emit('error', error_alert)

    # 实现其他必要方法...
    def show_pattern_context_menu(self, position):
        """显示形态右键菜单"""
        try:
            from optimization.ui_integration import UIIntegration
            
            # 获取选中的形态
            row = self.patterns_table.rowAt(position.y())
            if row < 0:
                return
                
            # 获取形态名称（第一列）
            pattern_name_item = self.patterns_table.item(row, 0)
            if not pattern_name_item:
                return
                
            pattern_name = pattern_name_item.text()
            
            # 创建并显示右键菜单
            ui_integration = UIIntegration(debug_mode=False)
            menu = ui_integration.create_pattern_context_menu(pattern_name)
            
            if menu:
                menu.exec_(self.patterns_table.viewport().mapToGlobal(position))
                logger.info(f"已显示形态 '{pattern_name}' 的右键菜单")
            else:
                logger.warning(f"无法为形态 '{pattern_name}' 创建右键菜单")
                
        except ImportError as e:
            logger.error(f"导入UIIntegration失败: {e}")
            QMessageBox.warning(
                self,
                "功能不可用",
                "形态优化功能暂时不可用，请检查相关模块是否已安装。"
            )
        except Exception as e:
            logger.error(f"显示形态右键菜单失败: {e}", exc_info=True)

    def show_pattern_detail(self):
        """显示形态详情"""
        pass

    def annotate_chart(self):
        """图表标注"""
        pass

    def export_patterns(self):
        """导出形态"""
        pass

    def start_prediction(self):
        """开始预测"""
        self.ai_prediction()

    def _get_export_specific_data(self):
        """获取形态分析特定的导出数据"""
        return {
            'analysis_type': 'pattern_analysis',
            'professional_patterns': getattr(self, 'professional_patterns', []),
            'ml_config': getattr(self, 'ml_config', {}),
            'pattern_cache_size': len(getattr(self, 'pattern_cache', {})),
            'ml_predictions': getattr(self, 'ml_predictions', {}),
            'pattern_statistics': getattr(self, 'pattern_statistics', {}),
            'current_sensitivity': getattr(self, 'sensitivity_slider', {}).value() if hasattr(self, 'sensitivity_slider') else 0.5,
            'realtime_enabled': getattr(self, 'realtime_cb', {}).isChecked() if hasattr(self, 'realtime_cb') else False
        }

    def _update_predictions_display(self, predictions):
        """更新AI预测显示 - 优化版本"""
        try:
            if not hasattr(self, 'prediction_text'):
                logger.warning("对象没有prediction_text属性")
                return

            # 格式化预测结果
            from datetime import datetime

            # 获取预测数据 - 修复数据提取
            if isinstance(predictions.get('direction'), dict):
                # 如果direction是字典，提取实际值
                direction_data = predictions.get('direction', {})
                direction = direction_data.get('direction', 'N/A')
                base_confidence = _pattern_score(direction_data)
            else:
                direction = predictions.get('direction', 'N/A')
                base_confidence = _pattern_score(predictions)

            confidence = predictions.get('confidence', base_confidence)
            # 未校准 score 不冒充置信度百分比
            _score = predictions.get('score')
            confidence_text = (f"未校准评分 {confidence:.3f}"
                               if isinstance(confidence, (int, float))
                               else f"未校准 score={_score}")
            if not isinstance(confidence, (int, float)):
                confidence = 0  # 仅供下方风险等级粗分, 不展示为置信度
            model_type = predictions.get('model_type', 'N/A')

            # 获取中文模型名称
            try:
                from core.services.ai_prediction_service import get_model_display_name
                model_display_name = get_model_display_name(model_type)
            except (ImportError, NameError) as e:
                logger.warning(f"无法导入 get_model_display_name: {e}")
                model_display_name = model_type

            prediction_horizon = predictions.get('prediction_horizon', 5)

            # 获取详细预测信息
            pattern_pred = predictions.get('pattern_prediction', {})
            trend_pred = predictions.get('trend_prediction', {})
            price_pred = predictions.get('price_prediction', {})
            pattern_pred = pattern_pred if isinstance(pattern_pred, dict) else {}
            trend_pred = trend_pred if isinstance(trend_pred, dict) else {}
            price_pred = price_pred if isinstance(price_pred, dict) else {}

            # 目标价只用预测真实输出;缺失/降级显示未知,禁止按方向合成
            current_price = price_pred.get('current_price')
            target_low = price_pred.get('target_low')
            target_high = price_pred.get('target_high')
            from core.bool_parsing import strict_bool as _sb_deg
            _degraded = any(_sb_deg(x.get(k)) for x in
                            (predictions, pattern_pred, trend_pred, price_pred)
                            for k in ('degraded', 'insufficient_data'))
            if _degraded:
                target_low = target_high = None
            if not current_price and hasattr(self, 'current_kdata') and self.current_kdata is not None:
                try:
                    current_price = float(self.current_kdata['close'].iloc[-1])
                except Exception:
                    current_price = None
            def _fmt_price(v):
                import math as _m_fp
                return (f"{v:.2f}" if isinstance(v, (int, float))
                        and not isinstance(v, bool) and _m_fp.isfinite(v) and v > 0
                        else "未知/数据不足")
            direction = direction or '未知/数据不足'

            # 获取风险等级:'false' 字符串不得真值冒充 AI 正常运行
            from core.bool_parsing import strict_bool as _sb_ai
            ai_model_used = _sb_ai(predictions.get('ai_model_used', False))
            fallback_reason = predictions.get('fallback_reason', '')

            # 计算风险等级(降级/未评估不判风险等级)
            if _degraded:
                risk_level = "未评估"
                risk_color = ""
            elif confidence > 0.8:
                risk_level = "低风险"
                risk_color = ""
            elif confidence > 0.6:
                risk_level = "中等风险"
                risk_color = ""
            else:
                risk_level = "高风险"
                risk_color = ""

            # 方向emoji
            if direction in ['上涨', '上升']:
                direction_emoji = ""
                direction_color = ""
            elif direction in ['下跌', '下降']:
                direction_emoji = ""
                direction_color = ""
            else:
                direction_emoji = ""
                direction_color = ""

            metadata = predictions.get('model_metadata') or {}
            metrics = metadata.get('metrics') or metadata.get('performance_metrics') or {}
            if not isinstance(metrics, dict):
                metrics = {}
            walk_forward = metrics.get('walk_forward') or {}
            if not isinstance(walk_forward, dict):
                walk_forward = {}
            net_return = metrics.get('net_return')
            avg_trades = metrics.get('avg_trades_per_step')
            sharpe = walk_forward.get('sharpe')
            max_drawdown = walk_forward.get('max_drawdown')
            win_rate = walk_forward.get('win_rate')
            
            import math as _m_met
            def _fin_met(v):
                return (isinstance(v, (int, float)) and not isinstance(v, bool)
                        and _m_met.isfinite(v))
            # 指标全缺/全NaN/bool 不得判有效:有限非bool至少一项真值
            has_valid_metrics = any(_fin_met(v) for v in
                                    [net_return, sharpe, max_drawdown, win_rate, avg_trades])
            if not has_valid_metrics:
                model_missing_hint = "\n⚠️ 模型绩效未评估（指标缺失/非有限），请前往【AI模型训练】模块训练模型后重新预测"
            else:
                model_missing_hint = ""
            net_return_text = f"{net_return*100:.2f}%" if _fin_met(net_return) else "未评估"
            sharpe_text = f"{sharpe:.2f}" if _fin_met(sharpe) else "未评估"
            drawdown_text = f"{max_drawdown:.4f}" if _fin_met(max_drawdown) else "未评估"
            win_rate_text = f"{win_rate*100:.1f}%" if _fin_met(win_rate) else "未评估"
            avg_trade_text = f"{avg_trades:.2f}" if _fin_met(avg_trades) else "未评估"

            text = f"""
{direction_emoji} AI智能预测报告
{'='*50}

{direction_color} 核心预测结果
┌─────────────────────────────────────────────┐
│  预测方向: {direction:<15} {confidence_text} 
│  风险等级: {risk_color} {risk_level:<12} 预测周期: {prediction_horizon}天 
│  使用模型: {model_display_name:<20} 
└─────────────────────────────────────────────┘

 价格分析
┌─────────────────────────────────────────────┐
│  当前价格: {_fmt_price(current_price)}
│  目标区间: {_fmt_price(target_low)} - {_fmt_price(target_high)}
│  支撑位:   {_fmt_price(target_low)}  (下跌支撑)
│  阻力位:   {_fmt_price(target_high)}  (上涨阻力)
│  价格幅度: {f"{(target_high-target_low)/current_price*100:.1f}%" if target_low and target_high and current_price else "未知"}
└─────────────────────────────────────────────┘

 详细分析
┌─────────────────────────────────────────────┐
│  形态信号: {(pattern_pred.get('direction') or '未知'):<8} 置信度: {pattern_pred.get('confidence') if pattern_pred.get('confidence') is not None else '未校准'} 
│  趋势信号: {(trend_pred.get('direction') or '未知'):<8} 置信度: {trend_pred.get('confidence') if trend_pred.get('confidence') is not None else '未校准'} 
│  价格信号: {(price_pred.get('direction') or '未知'):<8} 置信度: {price_pred.get('confidence') if price_pred.get('confidence') is not None else '未校准'} 
└─────────────────────────────────────────────┘

 模型绩效{model_missing_hint}
┌─────────────────────────────────────────────┐
│  净收益: {net_return_text:<10}   Sharpe: {sharpe_text:<8} 
│  最大回撤: {drawdown_text:<10}  胜率: {win_rate_text:<8} 
│  平均交易次数: {avg_trade_text:<10} 
└─────────────────────────────────────────────┘

 操作建议
┌─────────────────────────────────────────────┐
{'数据不足/预测降级,无交易建议' if _degraded else self._get_trading_advice(direction, confidence, risk_level)}
└─────────────────────────────────────────────┘

 技术信息
┌─────────────────────────────────────────────┐
│  AI模型状态: {' 正常运行' if ai_model_used else ' 降级模式'}                   
│  数据来源:   {'AI深度学习模型' if ai_model_used else '技术分析规则'}                 
│  {f'备注: {fallback_reason}' if fallback_reason else ('子预测降级/数据不足' if _degraded else '系统运行正常')}                       
└─────────────────────────────────────────────┘

 生成时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}

  免责声明: 本预测仅供参考，投资有风险，决策需谨慎！
"""

            self.prediction_text.setText(text)
            logger.info(f"AI预测结果已更新: {direction}, 未校准评分: {confidence:.3f}")

        except Exception as e:
            logger.error(f"更新AI预测显示失败: {e}")
            logger.error(traceback.format_exc())

            # 显示错误信息
            if hasattr(self, 'prediction_text'):
                self.prediction_text.setText(f" AI预测显示更新失败\n\n错误信息: {str(e)}\n\n请检查日志获取详细信息")

    def _get_trading_advice(self, direction, confidence, risk_level):
        """根据预测结果生成交易建议"""
        try:
            advice_lines = []

            if confidence > 0.8:
                if direction in ['上涨', '上升']:
                    advice_lines.append("强烈看多，建议逢低买入")
                    advice_lines.append("设置止损点，控制风险")
                elif direction in ['下跌', '下降']:
                    advice_lines.append("强烈看空，建议减仓观望")
                    advice_lines.append("持币为主，等待机会")
                else:
                    advice_lines.append("震荡格局，区间操作")
                    advice_lines.append("高抛低吸，控制仓位")
            elif confidence > 0.6:
                if direction in ['上涨', '上升']:
                    advice_lines.append("谨慎看多，小仓位试探")
                    advice_lines.append("严格止损，分批建仓")
                elif direction in ['下跌', '下降']:
                    advice_lines.append("谨慎看空，减少仓位")
                    advice_lines.append("密切观察，等待确认")
                else:
                    advice_lines.append("方向不明，暂时观望")
                    advice_lines.append("制定计划，等待信号")
            else:
                advice_lines.append("信号不强，建议观望")
                advice_lines.append("收集信息，耐心等待")

            # 格式化为固定宽度
            formatted_lines = []
            for line in advice_lines:
                if len(line) <= 44:
                    formatted_lines.append(f"│  {line:<42} │")
                else:
                    # 如果太长，截断
                    formatted_lines.append(f"│  {line[:42]:<42} │")

            return "\n".join(formatted_lines)

        except Exception:
            return "│  建议谨慎操作，做好风险控制                      │"

    def _open_ai_config_dialog(self):
        """打开AI预测配置对话框"""
        try:
            from gui.dialogs.ai_prediction_config_dialog import AIPredictionConfigDialog

            dialog = AIPredictionConfigDialog(self)

            # 连接配置变更信号
            dialog.config_changed.connect(self._on_ai_config_changed)

            # 显示对话框
            dialog.exec_()

        except Exception as e:
            logger.error(f"打开AI配置对话框失败: {e}")
            show_user_error(self, "错误", e, context='无法打开AI配置对话框:', level='critical')

    def _on_ai_config_changed(self, config_key: str, config_value: dict):
        """AI配置变更处理"""
        try:
            logger.info(f"AI配置 {config_key} 已更新")

            # 如果是模型配置变更，同步更新UI控件
            if config_key == 'model_config':
                # 更新预测天数
                prediction_horizon = config_value.get('prediction_horizon', 5)
                if hasattr(self, 'prediction_days'):
                    # 暂时断开信号连接，避免递归更新
                    self.prediction_days.valueChanged.disconnect()
                    self.prediction_days.setValue(prediction_horizon)
                    self.prediction_days.valueChanged.connect(self._on_prediction_days_changed)

                # 更新模型类型
                model_type = config_value.get('model_type', 'ensemble')
                if hasattr(self, 'model_combo'):
                    # 根据英文值找到对应的索引
                    for i in range(self.model_combo.count()):
                        if self.model_combo.itemData(i) == model_type:
                            # 暂时断开信号连接，避免递归更新
                            self.model_combo.currentTextChanged.disconnect()
                            self.model_combo.setCurrentIndex(i)
                            self.model_combo.currentTextChanged.connect(self._on_model_type_changed)
                            break

                # 更新评分阈值显示
                confidence_threshold = config_value.get('confidence_threshold', 0.7)
                if hasattr(self, 'confidence_threshold'):
                    self.confidence_threshold.setValue(confidence_threshold)

            # 如果AI预测服务存在，重新加载配置
            if hasattr(self, 'ai_prediction_service') and self.ai_prediction_service:
                self.ai_prediction_service.reload_config()

            # 显示配置更新提示
            if True:  # 使用Loguru日志
                logger.info(f"AI预测配置已更新: {config_key}")

            # 在状态栏显示更新提示（如果有的话）
            if hasattr(self, 'status_label'):
                self.status_label.setText(f" AI配置已更新: {config_key}")

        except Exception as e:
            logger.error(f"处理AI配置变更失败: {e}")
            # 显示错误提示
            if hasattr(self, 'status_label'):
                self.status_label.setText(f" 配置更新失败: {e}")

    def _extract_patterns_from_table(self):
        """从表格中提取形态数据(iter221B):空名行剔除;confidence
        域外(150%/-20%/NaN)置 None 未评估不保留假值;real_data 按
        已存分析结果同名匹配的来源标记,无匹配=未知 False。"""
        try:
            if not hasattr(self, 'patterns_table') or self.patterns_table.rowCount() == 0:
                return []
            _known = {}
            for _src in (getattr(self, 'analysis_results', None),
                         getattr(self, 'last_analysis_results', None)):
                if isinstance(_src, dict):
                    for _p in _src.get('patterns', []) or []:
                        if isinstance(_p, dict) and _p.get('name'):
                            _known.setdefault(str(_p['name']).strip(), _p)
            patterns = []
            _dropped = 0
            for row in range(self.patterns_table.rowCount()):
                try:
                    name_item = self.patterns_table.item(row, 0)
                    category_item = self.patterns_table.item(row, 1)
                    confidence_item = self.patterns_table.item(row, 2)
                    _name = name_item.text().strip() if name_item else ''
                    if not _name:
                        _dropped += 1
                        continue
                    _conf, _conf_status = None, 'unassessed'
                    if confidence_item is not None:
                        _txt = confidence_item.text().strip()
                        if _txt and _txt.upper() not in ('N/A', '--', 'NONE'):
                            try:
                                _v = (float(_txt.rstrip('%')) / 100.0
                                      if _txt.endswith('%') else float(_txt))
                            except ValueError:
                                _v = None
                            import math as _m221
                            if _v is not None and _m221.isfinite(_v) \
                                    and 0.0 <= _v <= 1.0:
                                _conf, _conf_status = _v, 'table_score'
                            else:
                                _conf_status = 'invalid_out_of_range'
                    _match = _known.get(_name)
                    _real = bool(_match and _match.get('real_data') is True)
                    patterns.append({
                        'name': _name,
                        'category': (category_item.text().strip()
                                     if category_item and category_item.text().strip()
                                     else '未分类'),
                        'confidence': _conf,  # 表格评分原值,域外=None未评估
                        'score': _conf,
                        'confidence_status': _conf_status,
                        'signal_type': self._infer_signal_type(_name),
                        'success_rate': None,  # 表格无成功率列,不编造
                        'real_data': _real,
                        'real_data_source': ('stored_result' if _match
                                             else 'table_unknown'),
                    })
                except Exception as e:
                    logger.warning(f"提取第{row}行形态数据失败: {e}")
                    _dropped += 1
                    continue
            self.last_table_extract_dropped = _dropped
            logger.info(f"从表格提取到 {len(patterns)} 个形态,剔除{_dropped}行")
            return patterns
        except Exception as e:
            logger.error(f"从表格提取形态数据失败: {e}")
            self.last_pattern_error = str(e)
            return _pattern_error_result(e)

    def _infer_signal_type(self, pattern_name):
        """根据形态名称推断信号类型"""
        pattern_name_lower = pattern_name.lower()

        bullish_keywords = [
            '锤子线', '启明星', '刺透形态', '上涨吞没', '底部形态',
            '锤子', '底', '启明', '刺透', '吞没', '上涨', '突破', '金叉',
            '多头', '买入', '买', '升', '黄金', '红', '阳',
            'hammer', 'bottom', 'morning', 'piercing', 'bullish', 'buy', 'up'
        ]
        
        bearish_keywords = [
            '上吊线', '黄昏星', '乌云盖顶', '下跌吞没', '顶部形态',
            '吊', '顶', '黄昏', '乌云', '吞没', '下跌', '死叉', '孕线',
            '空头', '卖出', '卖', '降', '死亡', '黑', '阴',
            'hanging', 'top', 'evening', 'dark_cloud', 'bearish', 'sell', 'down'
        ]
        
        neutral_keywords = [
            '十字星', '纺锤线', '等待形态', '观望形态', '中继形态',
            '十字', '纺锤', '等待', '观望', '中继', '持续',
            'doji', 'spinning', 'neutral', 'waiting'
        ]

        all_keywords = []
        for kw in bullish_keywords:
            all_keywords.append((kw, 'buy'))
        for kw in bearish_keywords:
            all_keywords.append((kw, 'sell'))
        for kw in neutral_keywords:
            all_keywords.append((kw, 'neutral'))
        
        all_keywords.sort(key=lambda x: len(x[0]), reverse=True)
        
        for keyword, signal in all_keywords:
            if keyword in pattern_name_lower:
                return signal
        
        return 'neutral'

    def _quick_pattern_analysis(self):
        """快速形态分析（用于回测前的数据准备）"""
        try:
            if not hasattr(self, 'current_kdata') or self.current_kdata is None:
                return []

            logger.info("执行快速形态分析...")

            # 简单的技术指标分析
            data = self.current_kdata.copy()
            patterns = []

            # 移动平均线分析
            if len(data) >= 20:
                data['ma5'] = data['close'].rolling(5).mean()
                data['ma20'] = data['close'].rolling(20).mean()

                # 金叉/死叉形态
                recent_data = data.tail(10)
                if len(recent_data) > 5:
                    ma5_above_ma20 = recent_data['ma5'].iloc[-1] > recent_data['ma20'].iloc[-1]
                    prev_ma5_above_ma20 = recent_data['ma5'].iloc[-5] > recent_data['ma20'].iloc[-5]

                    if ma5_above_ma20 and not prev_ma5_above_ma20:
                        patterns.append({
                            'name': '均线金叉',
                            'category': 'TREND',
                            'confidence': None, 'score': 0.75, 'confidence_calibrated': False,
                            'signal_type': 'bullish',
                            'success_rate': None,  # 未回测，不编造成功率
                            'success_rate_source': 'no_data',
                            'confidence_source': 'rule_prior_unvalidated',
                            'real_data': _kdata_real_data(self.current_kdata)[0],
                            'real_data_source': _kdata_real_data(self.current_kdata)[1]
                        })
                    elif not ma5_above_ma20 and prev_ma5_above_ma20:
                        patterns.append({
                            'name': '均线死叉',
                            'category': 'TREND',
                            'confidence': None, 'score': 0.72, 'confidence_calibrated': False,
                            'signal_type': 'bearish',
                            'success_rate': None,  # 未回测，不编造成功率
                            'success_rate_source': 'no_data',
                            'confidence_source': 'rule_prior_unvalidated',
                            'real_data': _kdata_real_data(self.current_kdata)[0],
                            'real_data_source': _kdata_real_data(self.current_kdata)[1]
                        })

            # 价格突破分析
            if len(data) >= 10:
                recent_high = data['high'].tail(10).max()
                recent_low = data['low'].tail(10).min()
                current_close = data['close'].iloc[-1]

                if current_close > recent_high * 0.98:
                    patterns.append({
                        'name': '向上突破',
                        'category': 'BREAKOUT',
                        'confidence': None, 'score': 0.70, 'confidence_calibrated': False,
                        'signal_type': 'bullish',
                        'success_rate': None,  # 未回测，不编造成功率
                        'success_rate_source': 'no_data',
                        'confidence_source': 'rule_prior_unvalidated',
                        'real_data': _kdata_real_data(self.current_kdata)[0],
                        'real_data_source': _kdata_real_data(self.current_kdata)[1]
                    })
                elif current_close < recent_low * 1.02:
                    patterns.append({
                        'name': '向下破位',
                        'category': 'BREAKOUT',
                        'confidence': None, 'score': 0.68, 'confidence_calibrated': False,
                        'signal_type': 'bearish',
                        'success_rate': None,  # 未回测，不编造成功率
                        'success_rate_source': 'no_data',
                        'confidence_source': 'rule_prior_unvalidated',
                        'real_data': _kdata_real_data(self.current_kdata)[0],
                        'real_data_source': _kdata_real_data(self.current_kdata)[1]
                    })

            logger.info(f"快速分析完成，检测到 {len(patterns)} 个形态")
            return patterns

        except Exception as e:
            logger.error(f"快速形态分析失败: {e}")
            return []

    def set_kdata(self, kdata):
        """设置K线数据 - 优化版本，避免立即触发形态扫描"""
        try:
            # 先设置数据，不立即刷新
            if kdata is not None:
                self.kdata = kdata
                self.current_kdata = kdata

                # 更新状态显示
                if hasattr(self, 'status_label'):
                    self.status_label.setText(f"数据已更新: {len(kdata)} 条记录")

                logger.info(f"形态分析: 设置K线数据成功，数据长度: {len(kdata)}")

                # 只有在标签页可见时才自动进行分析
                if hasattr(self, 'isVisible') and self.isVisible():
                    # 延迟执行形态识别，避免阻塞UI
                    if not hasattr(self, '_pattern_analysis_timer'):
                        self._pattern_analysis_timer = QTimer(self)
                        self._pattern_analysis_timer.setSingleShot(True)
                        self._pattern_analysis_timer.timeout.connect(self._delayed_pattern_analysis)

                    self._pattern_analysis_timer.start(300)  # 300ms后执行
            else:
                self.kdata = None
                self.current_kdata = None
                logger.warning("形态分析: 设置K线数据为空")

        except Exception as e:
            logger.error(f"形态分析: 设置K线数据失败: {e}")
            self.kdata = None
            self.current_kdata = None

    def _delayed_pattern_analysis(self):
        """延迟执行形态分析"""
        try:
            # 检查是否启用了自动分析
            if (hasattr(self, 'auto_scan_checkbox') and
                self.auto_scan_checkbox.isChecked() and
                    self.validate_kdata_with_warning()):

                logger.info("自动开始形态识别...")
                self.identify_patterns()
            else:
                logger.debug("跳过自动形态分析")

        except Exception as e:
            logger.error(f"延迟形态分析失败: {e}")

    def _on_backtest_completed(self, backtest_results: dict):
        """处理异步回测完成:空/失败结果不报完成不置进度100。"""
        try:
            from core.bool_parsing import strict_bool as _sb_bt, is_valid_bool_value as _ivb_bt
            _bad = None
            if not isinstance(backtest_results, dict) or not backtest_results:
                _bad = "回测无结果（空结果）"
            else:
                for _k in ('success', 'ok'):
                    if _k in backtest_results and (
                            not _ivb_bt(backtest_results[_k])
                            or not _sb_bt(backtest_results[_k])):
                        _bad = f"回测失败: {backtest_results.get('error') or _k + '=False'}"
                        break
                if _bad is None and backtest_results.get('error'):
                    _bad = f"回测失败: {backtest_results['error']}"
            if _bad:
                logger.error(_bad)
                if hasattr(self, 'progress_bar'):
                    self.progress_bar.setValue(0)
                    self.progress_bar.setVisible(False)
                if hasattr(self, 'status_label'):
                    self.status_label.setText("回测失败（无结果）" if "无结果" in _bad else "回测失败")
                self.hide_loading()
                if hasattr(self, '_backtest_worker') and self._backtest_worker is not None:
                    self._backtest_worker.deleteLater()
                    self._backtest_worker = None
                return
            logger.info("异步回测完成，正在处理结果...")
            self._display_backtest_results(backtest_results)
            from core.services.backtest_result_manager import BacktestResult
            import time
            backtest_result = BacktestResult(
                stock_code=getattr(self, 'stock_code', ''),
                stock_name=getattr(self, 'stock_name', ''),
                strategy_name="形态识别策略",
                backtest_time=time.time(),
                backtest_results=backtest_results,
                trades=backtest_results.get('trades', []),
                duration=backtest_results.get('duration', 0),
                is_professional=True
            )
            self.backtest_result_manager.add_result(backtest_result)
            _deg = _sb_bt(backtest_results.get('degraded')) or _sb_bt(
                backtest_results.get('partial'))
            if hasattr(self, 'progress_bar'):
                self.progress_bar.setValue(100)
                QTimer.singleShot(1000, lambda: self.progress_bar.setVisible(False))
            if hasattr(self, 'status_label'):
                self.status_label.setText(
                    "回测完成（降级/未评估）" if _deg else "回测完成")
            self.hide_loading()
            if hasattr(self, '_backtest_worker') and self._backtest_worker is not None:
                self._backtest_worker.deleteLater()
                self._backtest_worker = None
            logger.info("回测结果处理完成")
        except Exception as e:
            logger.error(f"处理回测结果失败: {str(e)}")
            self._on_backtest_error(f"处理回测结果失败: {str(e)}")

    def _on_backtest_progress(self, progress: int, message: str):
        """处理异步回测进度"""
        try:
            if hasattr(self, 'progress_bar'):
                self.progress_bar.setValue(progress)
            if hasattr(self, 'status_label'):
                self.status_label.setText(message)

            logger.debug(f"回测进度: {progress}% - {message}")

        except Exception as e:
            logger.error(f"更新回测进度失败: {str(e)}")

    def _on_backtest_error(self, error_message: str):
        """处理异步回测错误"""
        try:
            logger.error(f"异步回测失败: {error_message}")

            # 隐藏进度条
            if hasattr(self, 'progress_bar'):
                self.progress_bar.setVisible(False)
            if hasattr(self, 'status_label'):
                self.status_label.setText("回测失败")

            # 恢复界面状态
            self.hide_loading()

            # 显示错误信息
            QMessageBox.critical(self, "回测错误", f"异步回测失败:\n{error_message}")

        except Exception as e:
            logger.error(f"处理回测错误失败: {str(e)}")

    def resizeEvent(self, event):
        """窗口大小改变事件处理 - 使用基类统一响应式系统"""
        super().resizeEvent(event)

    def _update_responsive_layout(self):
        """更新响应式布局 - 已集成到基类统一系统"""
        pass
