#!/usr/bin/env python3
# -*- coding: utf-8 -*-
from core.utils.user_error import show_user_error

"""
AI功能控制面板

提供AI功能的统一控制和展示界面，包括：
- AI服务状态监控
- 预测结果展示
- 用户行为学习控制
- 配置推荐管理
- AI模型性能监控

作者: FactorWeave-Quant团队
版本: 1.0
"""

import sys
from typing import Dict, List, Optional, Any, Tuple
from dataclasses import dataclass, field
from enum import Enum
from datetime import datetime, timedelta

from PyQt5.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QGridLayout, QFormLayout,
    QGroupBox, QLabel, QPushButton, QComboBox, QSpinBox, QSlider,
    QProgressBar, QTableWidget, QTableWidgetItem, QHeaderView,
    QTabWidget, QTextEdit, QCheckBox, QDateTimeEdit, QTimeEdit,
    QListWidget, QListWidgetItem, QSplitter, QFrame, QScrollArea,
    QMessageBox, QDialog, QDialogButtonBox, QApplication, QTreeWidget,
    QTreeWidgetItem, QGraphicsView, QGraphicsScene, QGraphicsRectItem,
    QGraphicsTextItem, QGraphicsProxyWidget, QToolBar, QAction,
    QMenu, QActionGroup, QButtonGroup, QRadioButton, QLCDNumber,
    QDial, QCalendarWidget
)
from PyQt5.QtCore import (
    Qt, pyqtSignal, QTimer, QThread, QMutex, QMutexLocker,
    QPropertyAnimation, QEasingCurve, QParallelAnimationGroup,
    QDateTime, QTime, QDate, QSize, QSettings
)
from PyQt5.QtGui import (
    QFont, QColor, QPalette, QPixmap, QIcon, QPainter, QBrush, QPen,
    QLinearGradient, QRadialGradient, QFontMetrics
)

# 导入核心AI服务
try:
    from core.services.ai_prediction_service import AIPredictionService
    from core.ai.user_behavior_learner import UserBehaviorLearner
    from core.ai.config_recommendation_engine import ConfigRecommendationEngine
    from core.ai.config_impact_analyzer import ConfigImpactAnalyzer
    from core.ai.data_anomaly_detector import DataAnomalyDetector
    from core.ui_integration.ui_business_logic_adapter import get_ui_adapter
    from loguru import logger
    CORE_AVAILABLE = True
except ImportError as e:
    logger = None
    print(f"导入核心组件失败: {e}")
    CORE_AVAILABLE = False

logger = logger.bind(module=__name__) if logger else None



def _resolve_prediction_value(result):
    """prediction/result 别名按存在性互核,返回 (值, 是否冲突)。

    prediction=0/False/'' 是真实预测,不得用 or 被 result 覆盖;
    两别名都存在(非 None)且不一致时标冲突,不静默取一;
    都缺失返回 ('N/A', False)。
    """
    if not isinstance(result, dict):
        return 'N/A', False
    present = [(k, result[k]) for k in ('prediction', 'result')
               if k in result and result[k] is not None]
    if not present:
        return 'N/A', False
    if len(present) == 2:
        first, second = present[0][1], present[1][1]
        try:
            same = first == second
        except Exception:
            same = False
        # bool 与数值 0/1 等值不算同值(True==1 串义),NaN 与自身不等
        if isinstance(first, bool) != isinstance(second, bool):
            same = False
        if not isinstance(same, bool) or not same:
            return '冲突(prediction/result不一致)', True
    return present[0][1], False


def _valid_confidence(v):
    """置信度/未校准评分域 [0,1] 有限数值或 None(iter222B)。

    此前越界值被钳制到 0/1 冒充满分/零分;bool/字符串/NaN/Inf 同拒。
    """
    import math as _m
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    _f = float(v)
    return _f if _m.isfinite(_f) and 0.0 <= _f <= 1.0 else None


def _resolve_confidence(result):
    """score/confidence 别名互核:都存在且不一致标冲突返 None。"""
    if not isinstance(result, dict):
        return None
    _present = [(k, result[k]) for k in ('score', 'confidence')
                if k in result and result[k] is not None]
    if not _present:
        return None
    _vals = [_valid_confidence(v) for _k, v in _present]
    if any(v is None for v in _vals):
        return None
    if len(_vals) == 2 and abs(_vals[0] - _vals[1]) > 1e-9:
        return None
    return _vals[0]


def _resolve_or_register_service(service_cls, factory=None, initialize=False):
    """从服务容器解析服务；未注册时按 service_bootstrap 的方式懒注册。

    根因（2026-12-27 实测）：bootstrap_services() 只在 main.py 调用，
    下载页/AI页签单独实例化时容器为空，resolve 直接抛
    "Service X is not registered"，AI 页签全部控件降级/抛内部错误。
    与 UnifiedDataManager 昨晚的自建兜底同一路线；构造失败返回 None，
    调用方诚实降级，不假成功。
    """
    try:
        from core.containers import get_service_container
        from core.containers.service_container import ServiceScope
        container = get_service_container()
        if container is None:
            return None
        if not container.is_registered(service_cls):
            if factory is not None:
                container.register(service_cls, scope=ServiceScope.SINGLETON,
                                   factory=factory)
            else:
                container.register(service_cls, scope=ServiceScope.SINGLETON)
            logger.info(f"{service_cls.__name__} 未注册，已懒注册单例")
            svc = container.resolve(service_cls)
            if initialize and hasattr(svc, 'initialize'):
                svc.initialize()
            return svc
        return container.resolve(service_cls)
    except Exception as e:
        if logger:
            logger.warning(f"{service_cls.__name__} 初始化失败: {e}")
        return None


def _resolve_ai_prediction_service():
    if not CORE_AVAILABLE:
        return None
    return _resolve_or_register_service(AIPredictionService)


def _resolve_database_service():
    try:
        from core.services.database_service import DatabaseService
        from core.containers import get_service_container
        container = get_service_container()
        return _resolve_or_register_service(
            DatabaseService,
            factory=lambda: DatabaseService(service_container=container),
            initialize=True)
    except Exception as e:
        if logger:
            logger.warning(f"DatabaseService 初始化失败: {e}")
        return None


class AIServiceStatus(Enum):
    """AI服务状态"""
    ACTIVE = "active"
    INACTIVE = "inactive"
    ERROR = "error"
    LOADING = "loading"
    TRAINING = "training"


@dataclass
class AIModelInfo:
    """AI模型信息"""
    name: str
    version: str
    status: AIServiceStatus = AIServiceStatus.INACTIVE
    accuracy: Optional[float] = None  # None=未知，显示—，禁止默认编造
    last_trained: Optional[datetime] = None
    prediction_count: Optional[int] = None
    error_rate: Optional[float] = None
    confidence_threshold: float = 0.8
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class PredictionResult:
    """预测结果"""
    model_name: str
    prediction_type: str
    result: Any
    confidence: object = None  # 未校准评分,None=不适用不编造
    timestamp: datetime = field(default_factory=datetime.now)
    input_data: Dict[str, Any] = field(default_factory=dict)
    execution_time_ms: float = 0.0

    def __post_init__(self):
        # 越界置信度归 None 未评估,不钳制冒充满分
        self.confidence = _valid_confidence(self.confidence)
        import math as _m
        if isinstance(self.execution_time_ms, bool) \
                or not isinstance(self.execution_time_ms, (int, float)) \
                or not _m.isfinite(float(self.execution_time_ms)) \
                or self.execution_time_ms < 0:
            self.execution_time_ms = 0.0


class AIStatusWidget(QWidget):
    """AI状态监控组件"""

    def __init__(self, parent=None, ui_adapter=None):
        super().__init__(parent)
        self.ui_adapter = ui_adapter
        self.ai_models: Dict[str, AIModelInfo] = {}
        self.ai_prediction_service = None
        self.setup_ui()
        self.setup_timer()
        self.initialize_services()

    def initialize_services(self):
        """初始化AI服务（容器未注册时懒注册，见 _resolve_or_register_service）"""
        self.ai_prediction_service = _resolve_ai_prediction_service()

    def setup_ui(self):
        """设置UI"""
        layout = QVBoxLayout(self)

        # 总体状态区域
        overview_group = QGroupBox("AI系统总览")
        overview_layout = QGridLayout(overview_group)

        # AI服务状态指示器
        self.ai_status_label = QLabel("⚪ AI服务状态未知")
        self.ai_status_label.setStyleSheet("""
            QLabel {
                font-size: 14px;
                font-weight: bold;
                padding: 5px;
                border-radius: 3px;
                background-color: #d4edda;
                color: #155724;
            }
        """)
        overview_layout.addWidget(self.ai_status_label, 0, 0, 1, 2)

        # 活跃模型数
        overview_layout.addWidget(QLabel("活跃模型:"), 1, 0)
        self.active_models_lcd = QLCDNumber(2)
        self.active_models_lcd.setStyleSheet("QLCDNumber { background-color: #2c3e50; color: #3498db; }")
        overview_layout.addWidget(self.active_models_lcd, 1, 1)

        # 今日预测次数
        overview_layout.addWidget(QLabel("今日预测:"), 2, 0)
        self.predictions_today_lcd = QLCDNumber(4)
        self.predictions_today_lcd.setStyleSheet("QLCDNumber { background-color: #2c3e50; color: #e74c3c; }")
        overview_layout.addWidget(self.predictions_today_lcd, 2, 1)

        # 平均准确率
        overview_layout.addWidget(QLabel("平均准确率:"), 3, 0)
        self.accuracy_progress = QProgressBar()
        self.accuracy_progress.setRange(0, 100)
        self.accuracy_progress.setStyleSheet("""
            QProgressBar {
                border: 2px solid grey;
                border-radius: 5px;
                text-align: center;
            }
            QProgressBar::chunk {
                background-color: #3498db;
                border-radius: 3px;
            }
        """)
        overview_layout.addWidget(self.accuracy_progress, 3, 1)

        layout.addWidget(overview_group)

        # 模型详情表格
        models_group = QGroupBox("模型状态详情")
        models_layout = QVBoxLayout(models_group)

        self.models_table = QTableWidget()
        self.models_table.setAlternatingRowColors(True)
        self.models_table.setSelectionBehavior(QTableWidget.SelectRows)

        # 设置表格列
        columns = ["模型名称", "版本", "状态", "准确率", "预测次数", "错误率", "最后训练"]
        self.models_table.setColumnCount(len(columns))
        self.models_table.setHorizontalHeaderLabels(columns)

        # 设置列宽
        header = self.models_table.horizontalHeader()
        header.setStretchLastSection(True)
        header.setSectionResizeMode(0, QHeaderView.Stretch)

        models_layout.addWidget(self.models_table)

        layout.addWidget(models_group)

        # 控制按钮区域
        controls_layout = QHBoxLayout()

        # 刷新按钮
        refresh_btn = QPushButton("刷新状态")
        refresh_btn.clicked.connect(self.refresh_ai_status)
        controls_layout.addWidget(refresh_btn)

        # 重新训练按钮
        self.retrain_btn = QPushButton("🎓 重新训练")
        self.retrain_btn.clicked.connect(self.retrain_models)
        controls_layout.addWidget(self.retrain_btn)

        # 导出报告按钮
        export_btn = QPushButton("导出报告")
        export_btn.clicked.connect(self.export_report)
        controls_layout.addWidget(export_btn)

        controls_layout.addStretch()

        layout.addLayout(controls_layout)

        # 修复：加载真实数据而不是示例数据
        self.load_real_models()

    def setup_timer(self):
        """设置定时器"""
        self.update_timer = QTimer(self)
        self.update_timer.timeout.connect(self.update_status_display)
        self.update_timer.start(5000)  # 每5秒更新一次


    def load_real_models(self):
        """只展示服务真实返回；缺失指标为 None（显示—），服务级计数不按模型重复累加。"""
        self._service_total_predictions = None
        self._service_accuracy = None
        models = {}
        if self.ai_prediction_service:
            try:
                info = self.ai_prediction_service.get_enhanced_model_info() or {}
            except Exception as e:
                logger.warning(f"获取增强模型信息失败: {e}") if logger else None
                info = {}
            metrics = info.get('performance_metrics') or {}
            def _num(key):
                v = metrics.get(key)
                if v is None or isinstance(v, bool):
                    return None  # bool 不冒充 1.0 准确率/计数
                try:
                    _f = float(v)
                except (TypeError, ValueError):
                    return None
                return _f if _f == _f and abs(_f) != float('inf') else None
            acc = _num('prediction_accuracy')
            # 越界(如百分数85)不钳成满分,未知显示--
            self._service_accuracy = acc if acc is not None and 0.0 <= acc <= 1.0 else None
            total = _num('total_predictions')
            self._service_total_predictions = int(total) if total is not None and total >= 0 and total == int(total) else None
            failed = _num('failed_predictions')
            err = (failed / total) if (failed is not None and total and 0 <= failed <= total) else None
            for name in info.get('available_models') or []:
                # 服务只给聚合指标：不把同一总数/准确率复制到每个模型冒充单模型数据
                models[str(name)] = AIModelInfo(
                    name=str(name), version="—", status=AIServiceStatus.ACTIVE,
                    accuracy=None, prediction_count=None, error_rate=None, last_trained=None)
            if not models and metrics:
                models["AI预测服务（聚合）"] = AIModelInfo(
                    "AI预测服务（聚合）", "—",
                    AIServiceStatus.ACTIVE if (total or 0) > 0 else AIServiceStatus.INACTIVE,
                    accuracy=self._service_accuracy,
                    prediction_count=self._service_total_predictions,
                    error_rate=err, last_trained=None)
        self.ai_models = models
        self.update_models_table()
        self.update_overview_stats()


    def load_sample_models(self):
        """无示例模型：空状态。"""
        self.ai_models = {}
        self._service_total_predictions = None
        self._service_accuracy = None
        self.update_models_table()
        self.update_overview_stats()

    def update_models_table(self):
        """更新模型表格"""
        self.models_table.setRowCount(len(self.ai_models))

        for row, (name, model) in enumerate(self.ai_models.items()):
            # 模型名称
            name_item = QTableWidgetItem(model.name)
            self.models_table.setItem(row, 0, name_item)

            # 版本
            version_item = QTableWidgetItem(model.version)
            self.models_table.setItem(row, 1, version_item)

            # 状态
            status_colors = {
                AIServiceStatus.ACTIVE: "#2ecc71",
                AIServiceStatus.INACTIVE: "#95a5a6",
                AIServiceStatus.ERROR: "#e74c3c",
                AIServiceStatus.LOADING: "#f39c12",
                AIServiceStatus.TRAINING: "#3498db"
            }
            status_item = QTableWidgetItem(model.status.value.upper())
            status_item.setBackground(QColor(status_colors.get(model.status, "#95a5a6")))
            self.models_table.setItem(row, 2, status_item)

            # 准确率/错误率:None/bool/NaN/越界显—,不显0.0%假零
            def _pct(_v):
                return (f"{_v:.1%}" if isinstance(_v, (int, float))
                        and not isinstance(_v, bool) and _v == _v
                        and abs(_v) != float('inf') and 0.0 <= _v <= 1.0 else "—")
            accuracy_item = QTableWidgetItem(_pct(model.accuracy))
            self.models_table.setItem(row, 3, accuracy_item)

            # 预测次数:未知显—,不显0
            _cnt = model.prediction_count
            count_item = QTableWidgetItem(
                str(_cnt) if isinstance(_cnt, int) and not isinstance(_cnt, bool) and _cnt >= 0 else "—")
            self.models_table.setItem(row, 4, count_item)

            error_item = QTableWidgetItem(_pct(model.error_rate))
            self.models_table.setItem(row, 5, error_item)

            # 最后训练时间
            if model.last_trained:
                trained_text = model.last_trained.strftime("%Y-%m-%d %H:%M")
            else:
                trained_text = "—"
            trained_item = QTableWidgetItem(trained_text)
            self.models_table.setItem(row, 6, trained_item)


    def update_overview_stats(self):
        active_count = sum(1 for m in self.ai_models.values() if m.status == AIServiceStatus.ACTIVE)
        total = getattr(self, '_service_total_predictions', None)
        if total is None:
            known = [m.prediction_count for m in self.ai_models.values() if m.prediction_count is not None]
            total = known[0] if len(known) == 1 else None  # 多模型不求和，防聚合数重复
        acc = getattr(self, '_service_accuracy', None)
        if acc is None:
            known_acc = [m.accuracy for m in self.ai_models.values() if m.accuracy is not None]
            acc = sum(known_acc) / len(known_acc) if known_acc else None
        self.active_models_lcd.display(active_count)
        self.predictions_today_lcd.display(total if total is not None else "--")  # 未知计数显--不假零
        self.predictions_today_lcd.setToolTip("服务未返回预测计数" if total is None else "")
        if acc is None:
            self.accuracy_progress.setValue(0)
            self.accuracy_progress.setFormat("准确率未知")
        else:
            self.accuracy_progress.setValue(int(acc * 100))
            self.accuracy_progress.setFormat("%p%")
        if not self.ai_models:
            self.ai_status_label.setText("🔴 AI服务离线/无模型数据")
        elif active_count > 0:
            self.ai_status_label.setText("🟢 AI服务运行中")
        else:
            self.ai_status_label.setText("🔴 AI服务离线")

    def update_status_display(self):
        """修复：更新状态显示（不再随机修改数据）"""
        # 重新加载真实数据
        self.load_real_models()

    def refresh_ai_status(self):
        """修复：刷新AI状态（连接真实服务）"""
        logger.info("刷新AI服务状态")
        try:
            # 重新初始化服务
            self.initialize_services()
            # 重新加载模型数据
            self.load_real_models()
            # 更新显示
            self.update_status_display()
            QMessageBox.information(self, "刷新完成", "AI服务状态已更新" if self.ai_prediction_service else "AI服务不可用，已显示离线状态")
        except Exception as e:
            logger.error(f"刷新AI状态失败: {e}")
            show_user_error(self, "刷新失败", e, context='无法刷新AI服务状态:', level='warning')


    def retrain_models(self):
        """状态机 idle→starting→running→idle；防重入，启动确认后才标 TRAINING。"""
        if getattr(self, '_retrain_state', 'idle') != 'idle':
            QMessageBox.information(self, "训练中", "重训练已在进行中，请勿重复触发。")
            return
        reply = QMessageBox.question(
            self, "确认重训练", "确定要重新训练所有AI模型吗？这可能需要较长时间。",
            QMessageBox.Yes | QMessageBox.No)
        if reply != QMessageBox.Yes:
            return
        if not self.ai_prediction_service:
            QMessageBox.warning(self, "服务不可用", "AI预测服务不可用，无法进行模型训练")
            return
        if not (self.ui_adapter and hasattr(self.ui_adapter, 'retrain_ai_models')):
            QMessageBox.warning(self, "训练不可用", "AI模型重训练功能当前不可用：UI适配器未初始化。")
            return
        self._retrain_state = 'starting'
        self.retrain_btn.setEnabled(False)
        try:
            started = self.ui_adapter.retrain_ai_models()
        except Exception as e:
            self._finish_retrain()
            show_user_error(self, "训练失败", e, context='无法启动模型训练：', level='warning')
            return
        if not started:
            self._finish_retrain()
            QMessageBox.warning(self, "训练不可用",
                "AI预测服务未提供模型重训练接口，本次未启动任何训练。")
            return
        self._retrain_state = 'running'
        self._retrain_polls = 0
        for model in self.ai_models.values():
            if model.status == AIServiceStatus.ACTIVE:
                model.status = AIServiceStatus.TRAINING
        self.update_models_table()
        QMessageBox.information(self, "训练开始", "AI模型重训练已开始，请稍候...")
        QTimer.singleShot(2000, self._check_training_status)

    def _finish_retrain(self):
        self._retrain_state = 'idle'
        if hasattr(self, 'retrain_btn'):
            self.retrain_btn.setEnabled(True)
        self.load_real_models()


    def _check_training_status(self):
        if getattr(self, '_retrain_state', 'idle') != 'running':
            return
        self._retrain_polls = getattr(self, '_retrain_polls', 0) + 1
        # 优先查服务真实训练状态；无此接口则有界等待后如实恢复，不无限假 TRAINING
        checker = None
        for name in ('is_training', 'get_training_status', 'training_in_progress'):
            checker = getattr(self.ai_prediction_service, name, None) if self.ai_prediction_service else None
            if callable(checker):
                break
            checker = None
        if checker is not None:
            try:
                st = checker()
                running = st if isinstance(st, bool) else str(st).lower() in ('training', 'running', 'in_progress')
            except Exception:
                running = False
            if running and self._retrain_polls < 150:  # 最多约5分钟
                QTimer.singleShot(2000, self._check_training_status)
                return
            self._finish_retrain()
            return
        if self._retrain_polls < 3:
            QTimer.singleShot(2000, self._check_training_status)
            return
        logger.warning("服务无训练状态接口，重训练状态不可查询，已恢复显示") if logger else None
        self._finish_retrain()


    def _restore_models_after_training(self):
        self._finish_retrain()

    def export_report(self):
        """修复：导出AI状态报告（实际功能）"""
        try:
            from pathlib import Path
            import json

            # 生成报告数据
            report_data = {
                "生成时间": datetime.now().isoformat(),
                "AI服务状态": "运行中" if any(m.status == AIServiceStatus.ACTIVE for m in self.ai_models.values()) else "离线",
                "活跃模型数": sum(1 for m in self.ai_models.values() if m.status == AIServiceStatus.ACTIVE),
                "模型详情": [
                    {
                        "名称": model.name,
                        "版本": model.version,
                        "状态": model.status.value,
                        "准确率": model.accuracy,
                        "预测次数": model.prediction_count,
                        "错误率": model.error_rate,
                        "最后训练": model.last_trained.isoformat() if model.last_trained else None
                    }
                    for model in self.ai_models.values()
                ]
            }

            # 保存为JSON文件
            report_path = Path("ai_status_report.json")
            with open(report_path, 'w', encoding='utf-8') as f:
                json.dump(report_data, f, ensure_ascii=False, indent=2)

            logger.info(f"AI状态报告已导出: {report_path}")
            QMessageBox.information(self, "导出完成", f"AI状态报告已导出到:\n{report_path.absolute()}")

        except Exception as e:
            logger.error(f"导出报告失败: {e}")
            show_user_error(self, "导出失败", e, context='导出报告失败:', level='critical')


class PredictionDisplayWidget(QWidget):
    """预测结果展示组件"""

    def __init__(self, parent=None, ui_adapter=None):
        super().__init__(parent)
        self.ui_adapter = ui_adapter
        self.predictions: List[PredictionResult] = []
        self.ai_prediction_service = None
        self.setup_ui()
        self.setup_timer()
        self.initialize_services()

    def initialize_services(self):
        """初始化AI服务（容器未注册时懒注册，见 _resolve_or_register_service）"""
        self.ai_prediction_service = _resolve_ai_prediction_service()

    def setup_ui(self):
        """设置UI"""
        layout = QVBoxLayout(self)

        # 预测控制区域
        control_group = QGroupBox("预测控制")
        control_layout = QHBoxLayout(control_group)

        # 预测类型选择
        control_layout.addWidget(QLabel("预测类型:"))
        self.prediction_type_combo = QComboBox()
        self.prediction_type_combo.addItems([
            "执行时间预测", "参数优化建议", "异常检测", "性能预测", "资源需求预测"
        ])
        control_layout.addWidget(self.prediction_type_combo)

        # 置信度阈值
        control_layout.addWidget(QLabel("未校准评分阈值:"))
        self.confidence_slider = QSlider(Qt.Horizontal)
        self.confidence_slider.setRange(50, 99)
        self.confidence_slider.setValue(80)
        control_layout.addWidget(self.confidence_slider)

        self.confidence_label = QLabel("80%")
        control_layout.addWidget(self.confidence_label)

        # 执行预测按钮
        predict_btn = QPushButton("执行预测")
        predict_btn.clicked.connect(self.execute_prediction)
        control_layout.addWidget(predict_btn)

        control_layout.addStretch()

        layout.addWidget(control_group)

        # 预测结果展示区域
        results_group = QGroupBox("预测结果")
        results_layout = QVBoxLayout(results_group)

        # 结果表格
        self.results_table = QTableWidget()
        self.results_table.setAlternatingRowColors(True)
        self.results_table.setSelectionBehavior(QTableWidget.SelectRows)

        # 设置表格列
        columns = ["时间", "预测类型", "结果", "未校准评分", "执行时间", "状态"]
        self.results_table.setColumnCount(len(columns))
        self.results_table.setHorizontalHeaderLabels(columns)

        # 设置列宽
        header = self.results_table.horizontalHeader()
        header.setStretchLastSection(True)

        results_layout.addWidget(self.results_table)

        layout.addWidget(results_group)

        # 预测统计区域
        stats_group = QGroupBox("预测统计")
        stats_layout = QGridLayout(stats_group)

        # 今日预测次数
        stats_layout.addWidget(QLabel("今日预测:"), 0, 0)
        self.daily_predictions_label = QLabel("0")
        stats_layout.addWidget(self.daily_predictions_label, 0, 1)

        # 平均置信度
        stats_layout.addWidget(QLabel("平均未校准评分:"), 1, 0)
        self.avg_confidence_label = QLabel("--")  # 置信度缺失显未评估,不填0/0.5
        stats_layout.addWidget(self.avg_confidence_label, 1, 1)

        # 成功率
        stats_layout.addWidget(QLabel("高分占比:"), 2, 0)
        self.success_rate_label = QLabel("0%")
        stats_layout.addWidget(self.success_rate_label, 2, 1)

        layout.addWidget(stats_group)

        # 连接信号
        self.confidence_slider.valueChanged.connect(
            lambda v: self.confidence_label.setText(f"{v}%")
        )

    def setup_timer(self):
        """设置定时器"""
        self.update_timer = QTimer(self)
        self.update_timer.timeout.connect(self.update_statistics)
        self.update_timer.start(10000)  # 每10秒更新统计

    def execute_prediction(self):
        """修复：执行预测（使用真实服务）"""
        prediction_type_text = self.prediction_type_combo.currentText()
        confidence_threshold = self.confidence_slider.value() / 100.0

        import time
        start_time = time.time()

        try:
            if not self.ai_prediction_service:
                QMessageBox.warning(self, "服务不可用", "AI预测服务不可用，无法执行预测")
                return

            # 修复：映射UI预测类型到后端PredictionType
            from core.services.ai_prediction_service import PredictionType

            prediction_type_map = {
                "执行时间预测": PredictionType.EXECUTION_TIME,
                "参数优化建议": PredictionType.PARAMETER_OPTIMIZATION,
                "异常检测": PredictionType.ANOMALY,
            }

            prediction_type = prediction_type_map.get(prediction_type_text)
            if not prediction_type:
                QMessageBox.warning(self, "无效类型", f"不支持的预测类型: {prediction_type_text}")
                return

            # 修复：准备预测数据（从UI适配器或当前任务获取）
            prediction_data = {}
            if self.ui_adapter:
                # 尝试从适配器获取当前任务信息
                try:
                    if hasattr(self.ui_adapter, 'get_current_task_config'):
                        task_config = self.ui_adapter.get_current_task_config()
                        if task_config:
                            prediction_data = {
                                'task_id': getattr(task_config, 'task_id', ''),
                                'symbols_count': len(getattr(task_config, 'symbols', [])),
                                'batch_size': getattr(task_config, 'batch_size', 100),
                                'max_workers': getattr(task_config, 'max_workers', 4),
                                'data_source': getattr(task_config, 'data_source', ''),
                                'asset_type': getattr(task_config, 'asset_type', ''),
                            }
                except Exception as e:
                    logger.warning(f"获取任务配置失败: {e}")

            # 修复：优先通过UI适配器调用预测服务
            # 修复：将PredictionType枚举转换为字符串（后端期望字符串）
            prediction_type_str = prediction_type.value if hasattr(prediction_type, 'value') else str(prediction_type)

            prediction_result = None
            if self.ui_adapter and hasattr(self.ui_adapter, 'execute_ai_prediction'):
                try:
                    prediction_result = self.ui_adapter.execute_ai_prediction(prediction_type_str, prediction_data)
                except Exception as e:
                    logger.warning(f"通过UI适配器执行预测失败: {e}，降级到直接调用服务")

            # 降级：直接调用服务
            if not prediction_result and self.ai_prediction_service:
                try:
                    # 修复：后端predict方法期望PredictionType枚举或字符串
                    prediction_result = self.ai_prediction_service.predict(prediction_type, prediction_data)
                except Exception as e:
                    logger.error(f"直接调用预测服务也失败: {e}")

            if not prediction_result:
                QMessageBox.warning(self, "预测失败", "无法执行预测，请检查服务状态")
                return

            execution_time = (time.time() - start_time) * 1000  # 转换为毫秒

            if prediction_result:
                # 修复：安全地解析预测结果
                if not isinstance(prediction_result, dict):
                    logger.warning(f"prediction_result不是字典类型: {type(prediction_result)}")
                    prediction_result = {}

                result_value, _alias_conflict = _resolve_prediction_value(prediction_result)
                if _alias_conflict and logger:
                    logger.warning(
                        f"预测结果别名冲突 prediction={prediction_result.get('prediction')!r} "
                        f"result={prediction_result.get('result')!r},已标冲突不取一")
                confidence = _resolve_confidence(prediction_result)

                # 格式化结果
                if prediction_type == PredictionType.EXECUTION_TIME:
                    if isinstance(result_value, (int, float)):
                        result_str = f"{result_value:.1f} 分钟" if result_value > 1 else f"{result_value * 60:.1f} 秒"
                    else:
                        result_str = str(result_value)
                elif prediction_type == PredictionType.PARAMETER_OPTIMIZATION:
                    if isinstance(result_value, dict):
                        result_str = f"建议批处理大小: {result_value.get('batch_size', 'N/A')}"
                    else:
                        result_str = str(result_value)
                else:
                    result_str = str(result_value)

                # 创建预测结果对象
                prediction = PredictionResult(
                    model_name="AI预测引擎",
                    prediction_type=prediction_type_text,
                    result=result_str,
                    confidence=confidence,
                    execution_time_ms=execution_time,
                    input_data=prediction_data
                )

                if confidence is None or confidence >= confidence_threshold:
                    self.add_prediction_result(prediction)
                    QMessageBox.information(
                        self, "预测完成",
                        f"预测类型: {prediction_type_text}\n"
                        f"结果: {result_str}\n"
                        f"未校准评分: {confidence:.3f}\n" if confidence is not None else
                        f"预测类型: {prediction_type_text}\n结果: {result_str}\n未校准评分: 不适用\n"
                        f"执行时间: {execution_time:.1f}ms"
                    )
                else:
                    QMessageBox.warning(
                        self, "评分不足",
                        f"未校准评分 ({confidence:.3f}) 低于阈值 ({confidence_threshold:.3f})"
                    )
            else:
                QMessageBox.warning(self, "预测失败", "无法获取预测结果，请检查服务状态")

        except Exception as e:
            logger.error(f"执行预测失败: {e}")
            import traceback
            logger.error(traceback.format_exc())
            show_user_error(self, "预测错误", e, context='执行预测时发生错误:', level='critical')

    def add_prediction_result(self, prediction: PredictionResult):
        """添加预测结果"""
        self.predictions.append(prediction)

        # 限制结果数量
        if len(self.predictions) > 100:
            self.predictions = self.predictions[-100:]

        self.update_results_table()
        self.update_statistics()

    def update_results_table(self):
        """更新结果表格"""
        # 显示最近的20个结果
        recent_predictions = self.predictions[-20:]
        self.results_table.setRowCount(len(recent_predictions))

        for row, prediction in enumerate(reversed(recent_predictions)):
            # 时间
            time_item = QTableWidgetItem(prediction.timestamp.strftime("%H:%M:%S"))
            self.results_table.setItem(row, 0, time_item)

            # 预测类型
            type_item = QTableWidgetItem(prediction.prediction_type)
            self.results_table.setItem(row, 1, type_item)

            # 结果
            result_item = QTableWidgetItem(str(prediction.result))
            self.results_table.setItem(row, 2, result_item)

            # 置信度
            import math as _m
            _conf_ok = _valid_confidence(prediction.confidence) is not None
            confidence_item = QTableWidgetItem(
                f"{prediction.confidence:.3f}" if _conf_ok else "未校准/未评估")
            if not _conf_ok:
                pass
            elif prediction.confidence >= 0.9:
                confidence_item.setBackground(QColor("#d4edda"))
            elif prediction.confidence >= 0.7:
                confidence_item.setBackground(QColor("#fff3cd"))
            else:
                confidence_item.setBackground(QColor("#f8d7da"))
            self.results_table.setItem(row, 3, confidence_item)

            # 执行时间
            time_item = QTableWidgetItem(f"{prediction.execution_time_ms:.1f}ms")
            self.results_table.setItem(row, 4, time_item)

            # 状态
            status = "未校准" if _valid_confidence(prediction.confidence) is None else ("高分" if prediction.confidence >= 0.7 else "低分")
            status_item = QTableWidgetItem(status)
            self.results_table.setItem(row, 5, status_item)

    def update_statistics(self):
        """更新统计信息"""
        if not self.predictions:
            self.daily_predictions_label.setText("0")
            self.avg_confidence_label.setText("--")
            self.success_rate_label.setText("--")
            return

        # 今日预测次数
        today = datetime.now().date()
        daily_count = sum(1 for p in self.predictions if p.timestamp.date() == today)
        self.daily_predictions_label.setText(str(daily_count))

        _scored = [c for c in (_valid_confidence(p.confidence) for p in self.predictions) if c is not None]
        if _scored:
            avg_confidence = sum(_scored) / len(_scored)
            self.avg_confidence_label.setText(f"{avg_confidence:.3f}")
        else:
            self.avg_confidence_label.setText("不适用")

        if _scored:
            success_rate = sum(1 for c in _scored if c >= 0.7) / len(_scored)
            self.success_rate_label.setText(f"{success_rate:.1%}")
        else:
            self.success_rate_label.setText("不适用")  # 无已评分不冒充0.0%实测

    def simulate_predictions(self):
        """修复：移除自动模拟预测（不再使用随机数据）"""
        # 不再自动生成模拟预测，用户需要手动点击"执行预测"按钮
        pass


class UserBehaviorWidget(QWidget):
    """用户行为学习组件"""

    def __init__(self, parent=None, ui_adapter=None):
        super().__init__(parent)
        self.ui_adapter = ui_adapter
        self.user_behavior_learner = None
        self.setup_ui()
        self.initialize_services()
        self.load_real_data()

    def initialize_services(self):
        """初始化用户行为学习服务"""
        if CORE_AVAILABLE:
            try:
                self.user_behavior_learner = UserBehaviorLearner()
                logger.info("用户行为学习器初始化成功")
            except Exception as e:
                logger.warning(f"用户行为学习器初始化失败: {e}")
                self.user_behavior_learner = None

    def setup_ui(self):
        """设置UI"""
        layout = QVBoxLayout(self)

        # 学习控制区域
        control_group = QGroupBox("🧠 学习控制")
        control_layout = QFormLayout(control_group)

        # 学习模式
        self.learning_mode_combo = QComboBox()
        self.learning_mode_combo.addItems(["自动学习", "手动学习", "暂停学习"])
        control_layout.addRow("学习模式:", self.learning_mode_combo)

        # 学习速率
        self.learning_rate_slider = QSlider(Qt.Horizontal)
        self.learning_rate_slider.setRange(1, 10)
        self.learning_rate_slider.setValue(5)
        learning_rate_layout = QHBoxLayout()
        learning_rate_layout.addWidget(self.learning_rate_slider)
        self.learning_rate_label = QLabel("0.5")
        learning_rate_layout.addWidget(self.learning_rate_label)
        control_layout.addRow("学习速率:", learning_rate_layout)

        # 修复：数据保留期（暂时仅显示，实际应用需要后端支持）
        self.retention_spin = QSpinBox()
        self.retention_spin.setRange(7, 365)
        self.retention_spin.setValue(30)
        self.retention_spin.setSuffix("天")
        control_layout.addRow("数据保留期:", self.retention_spin)
        # 注意：数据保留期设置需要后端UserBehaviorLearner支持set_retention_period方法
        # 当前版本仅显示，实际应用需要后端实现

        layout.addWidget(control_group)

        # 学习进度区域
        progress_group = QGroupBox("学习进度")
        progress_layout = QGridLayout(progress_group)

        # 总体学习进度
        progress_layout.addWidget(QLabel("总体进度:"), 0, 0)
        self.overall_progress = QProgressBar()
        self.overall_progress.setRange(0, 100)
        self.overall_progress.setValue(0)
        progress_layout.addWidget(self.overall_progress, 0, 1)

        # 用户偏好学习
        progress_layout.addWidget(QLabel("用户偏好:"), 1, 0)
        self.preference_progress = QProgressBar()
        self.preference_progress.setRange(0, 100)
        self.preference_progress.setValue(0)
        progress_layout.addWidget(self.preference_progress, 1, 1)

        # 操作模式学习
        progress_layout.addWidget(QLabel("操作模式:"), 2, 0)
        self.pattern_progress = QProgressBar()
        self.pattern_progress.setRange(0, 100)
        self.pattern_progress.setValue(0)
        progress_layout.addWidget(self.pattern_progress, 2, 1)

        layout.addWidget(progress_group)

        # 学习统计区域
        stats_group = QGroupBox("学习统计")
        stats_layout = QFormLayout(stats_group)

        # 学习样本数
        self.samples_label = QLabel("0")
        stats_layout.addRow("学习样本数:", self.samples_label)

        # 识别模式数
        self.patterns_label = QLabel("0")
        stats_layout.addRow("识别模式数:", self.patterns_label)

        # 推荐准确率
        self.recommendation_accuracy_label = QLabel("--")
        stats_layout.addRow("推荐准确率:", self.recommendation_accuracy_label)

        # 最后更新时间
        self.last_update_label = QLabel("从未更新")
        stats_layout.addRow("最后更新:", self.last_update_label)

        layout.addWidget(stats_group)

        # 用户行为洞察
        insights_group = QGroupBox("[INFO] 行为洞察")
        insights_layout = QVBoxLayout(insights_group)

        self.insights_text = QTextEdit()
        self.insights_text.setMaximumHeight(150)
        self.insights_text.setReadOnly(True)
        self.insights_text.setText("正在加载用户行为数据...")
        insights_layout.addWidget(self.insights_text)

        layout.addWidget(insights_group)

        # 刷新按钮
        refresh_btn = QPushButton("刷新数据")
        refresh_btn.clicked.connect(self.load_real_data)
        layout.addWidget(refresh_btn)

        # 连接信号
        self.learning_rate_slider.valueChanged.connect(
            lambda v: self.learning_rate_label.setText(f"{v/10:.1f}")
        )

        # 修复：连接学习模式切换信号
        self.learning_mode_combo.currentTextChanged.connect(self.on_learning_mode_changed)

        # 修复：连接数据保留期更改信号
        self.retention_spin.valueChanged.connect(self._on_retention_changed)

    def load_real_data(self):
        """修复：加载真实用户行为数据（优先使用UI适配器）"""
        try:
            # 修复：优先通过UI适配器获取用户行为统计
            behavior_stats = None
            if self.ui_adapter and hasattr(self.ui_adapter, 'get_user_behavior_stats'):
                try:
                    behavior_stats = self.ui_adapter.get_user_behavior_stats()
                except Exception as e:
                    logger.warning(f"通过UI适配器获取用户行为统计失败: {e}")

            # 降级：直接使用用户行为学习器
            if not behavior_stats or not behavior_stats.get('available'):
                if not self.user_behavior_learner:
                    self.insights_text.setText("用户行为学习器不可用")
                    return

                # 修复：获取真实用户ID（从UI适配器或使用默认值）
                user_id = "default_user"
                if self.ui_adapter:
                    try:
                        if hasattr(self.ui_adapter, 'get_current_user_id'):
                            user_id = self.ui_adapter.get_current_user_id() or user_id
                        else:
                            # 如果没有get_current_user_id方法，使用默认值
                            logger.debug("UI适配器没有get_current_user_id方法，使用默认用户ID")
                    except Exception as e:
                        logger.warning(f"获取用户ID失败: {e}")

                # 修复：获取真实用户画像
                user_profile = self.user_behavior_learner.get_user_profile(user_id, force_refresh=False)
            else:
                # 使用UI适配器返回的数据
                try:
                    stats = behavior_stats.get('stats', {})
                    if not isinstance(stats, dict):
                        logger.warning(f"behavior_stats.stats不是字典类型: {type(stats)}")
                        stats = {}

                    # 从stats中提取数据并更新UI（使用安全的get方法）
                    _ta = stats.get('total_actions')
                    total_actions = _ta if isinstance(_ta, int) and not isinstance(_ta, bool) and _ta >= 0 else None
                    self.samples_label.setText(f"{total_actions:,}" if total_actions is not None else "--")

                    preferred_patterns = stats.get('preferred_patterns')
                    patterns_count = len(preferred_patterns) if isinstance(preferred_patterns, (list, dict)) else None
                    self.patterns_label.setText(str(patterns_count) if patterns_count is not None else "--")

                    recommendation_accuracy = stats.get('recommendation_acceptance_rate')
                    import math as _m121
                    if (isinstance(recommendation_accuracy, (int, float))
                            and not isinstance(recommendation_accuracy, bool)
                            and _m121.isfinite(recommendation_accuracy)
                            and 0.0 <= recommendation_accuracy <= 1.0):
                        self.recommendation_accuracy_label.setText(f"{recommendation_accuracy:.1%}")
                    else:
                        self.recommendation_accuracy_label.setText("--")

                    last_updated = stats.get('last_updated')
                    if last_updated:
                        if isinstance(last_updated, str):
                            self.last_update_label.setText(last_updated)
                        elif hasattr(last_updated, 'strftime'):
                            self.last_update_label.setText(last_updated.strftime("%Y-%m-%d %H:%M:%S"))
                        else:
                            self.last_update_label.setText(str(last_updated))
                    else:
                        self.last_update_label.setText("从未更新")

                    # 更新进度条
                    if total_actions:
                        overall_progress = min(100, max(0, int((total_actions / 1000) * 100)))
                        self.overall_progress.setValue(overall_progress)

                        preferences = stats.get('preferences', {})
                        if not isinstance(preferences, dict):
                            preferences = {}
                        preference_progress = min(100, max(0, int((len(preferences) / 10) * 100)))
                        self.preference_progress.setValue(preference_progress)

                        pattern_progress = min(100, max(0, int(((patterns_count or 0) / 20) * 100)))
                        self.pattern_progress.setValue(pattern_progress)
                    else:
                        self.overall_progress.setValue(0)
                        self.preference_progress.setValue(0)
                        self.pattern_progress.setValue(0)

                    # 显示洞察
                    insights_lines = []
                    frequent_actions = stats.get('frequent_actions')
                    if frequent_actions:
                        if isinstance(frequent_actions, list) and len(frequent_actions) > 0:
                            insights_lines.append(f"• 最常用操作: {frequent_actions[0]}")
                        elif isinstance(frequent_actions, dict) and len(frequent_actions) > 0:
                            insights_lines.append(f"• 最常用操作: {list(frequent_actions.keys())[0]}")

                    time_patterns = stats.get('time_patterns')
                    if time_patterns and isinstance(time_patterns, dict):
                        peak_hour = time_patterns.get('peak_hour', 'N/A')
                        insights_lines.append(f"• 活跃时段: {peak_hour}点")

                    if isinstance(recommendation_accuracy, (int, float)) and not isinstance(recommendation_accuracy, bool) and 0 < recommendation_accuracy <= 1:
                        insights_lines.append(f"• AI推荐接受率: {recommendation_accuracy:.1%}")

                    if insights_lines:
                        self.insights_text.setText("\n".join(insights_lines))
                    else:
                        self.insights_text.setText("暂无用户行为数据，系统将开始学习您的使用习惯")

                    return  # 已处理UI适配器数据，直接返回
                except Exception as e:
                    logger.error(f"处理UI适配器返回的用户行为数据失败: {e}")
                    import traceback
                    logger.error(traceback.format_exc())
                    # 降级到默认显示
                    self.insights_text.setText(f"加载数据时发生错误: {str(e)}")
                    return

            if user_profile:
                # 更新学习样本数(缺失/非法显--,不假零不崩)
                _ta2 = getattr(user_profile, 'total_actions', None)
                total_actions = _ta2 if isinstance(_ta2, int) and not isinstance(_ta2, bool) and _ta2 >= 0 else None
                self.samples_label.setText(f"{total_actions:,}" if total_actions is not None else "--")

                _pp = getattr(user_profile, 'preferred_patterns', None)
                patterns_count = len(_pp) if isinstance(_pp, (list, dict)) else None
                self.patterns_label.setText(str(patterns_count) if patterns_count is not None else "--")

                # 更新推荐准确率(None/越界显--,不显0.0%)
                recommendation_accuracy = getattr(user_profile, 'recommendation_acceptance_rate', None)
                import math as _m_acc
                self.recommendation_accuracy_label.setText(
                    f"{recommendation_accuracy:.1%}"
                    if isinstance(recommendation_accuracy, (int, float))
                    and not isinstance(recommendation_accuracy, bool)
                    and _m_acc.isfinite(recommendation_accuracy)
                    and 0.0 <= recommendation_accuracy <= 1.0 else "--")

                # 更新最后更新时间
                last_updated = getattr(user_profile, 'last_updated', None)
                if last_updated:
                    self.last_update_label.setText(last_updated.strftime("%Y-%m-%d %H:%M:%S"))
                else:
                    self.last_update_label.setText("从未更新")

                # 更新学习进度（基于样本数估算）
                if total_actions:
                    # 假设1000个样本为100%进度
                    overall_progress = min(100, int((total_actions / 1000) * 100))
                    self.overall_progress.setValue(overall_progress)

                    # 用户偏好进度（基于偏好数据）
                    preference_progress = min(100, int((len(getattr(user_profile, 'preferences', {})) / 10) * 100))
                    self.preference_progress.setValue(preference_progress)

                    # 操作模式进度（基于模式数）
                    pattern_progress = min(100, int(((patterns_count or 0) / 20) * 100))
                    self.pattern_progress.setValue(pattern_progress)

                # 修复：获取真实行为洞察（behavior_analysis是字典，不是对象）
                behavior_analysis = None
                try:
                    behavior_analysis = self.user_behavior_learner.get_user_behavior_analysis(user_id)
                except Exception as e:
                    logger.warning(f"获取行为分析失败: {e}")

                insights_lines = []
                if behavior_analysis and isinstance(behavior_analysis, dict):
                    # 修复：从字典中提取洞察信息
                    # 提取常用操作（从action_distribution）
                    action_distribution = behavior_analysis.get('action_distribution', {})
                    if action_distribution:
                        if isinstance(action_distribution, dict):
                            # 按使用频率排序
                            sorted_actions = sorted(action_distribution.items(), key=lambda x: x[1], reverse=True)
                            if sorted_actions:
                                most_frequent_action = sorted_actions[0][0]
                                insights_lines.append(f"• 最常用操作: {most_frequent_action}")
                        elif isinstance(action_distribution, list) and len(action_distribution) > 0:
                            insights_lines.append(f"• 最常用操作: {action_distribution[0]}")

                    # 提取时间模式
                    time_patterns = behavior_analysis.get('time_patterns', {})
                    if time_patterns and isinstance(time_patterns, dict):
                        peak_hour = time_patterns.get('peak_hour')
                        if peak_hour is not None:
                            insights_lines.append(f"• 活跃时段: {peak_hour}点")

                    if hasattr(user_profile, 'preferences'):
                        prefs = user_profile.preferences
                        if prefs:
                            insights_lines.append(f"• 偏好配置: {list(prefs.keys())[0] if prefs else 'N/A'}")

                    # 获取推荐准确率
                    if isinstance(recommendation_accuracy, (int, float)) and not isinstance(recommendation_accuracy, bool) and 0 < recommendation_accuracy <= 1:
                        insights_lines.append(f"• AI推荐接受率: {recommendation_accuracy:.1%}")

                # 修复：获取用户推荐
                recommendations = self.user_behavior_learner.get_user_recommendations(user_id, limit=3)
                if recommendations:
                    insights_lines.append(f"• 当前有 {len(recommendations)} 个活跃推荐")

                if insights_lines:
                    self.insights_text.setText("\n".join(insights_lines))
                else:
                    self.insights_text.setText("暂无用户行为数据，系统将开始学习您的使用习惯")
            else:
                # 没有用户画像，显示默认信息
                self.samples_label.setText("--")
                self.patterns_label.setText("--")
                self.recommendation_accuracy_label.setText("--/未评估")
                self.last_update_label.setText("从未更新")
                self.overall_progress.setValue(0)
                self.preference_progress.setValue(0)
                self.pattern_progress.setValue(0)
                self.insights_text.setText("暂无用户行为数据，系统将开始学习您的使用习惯")

        except Exception as e:
            logger.error(f"加载用户行为数据失败: {e}")
            import traceback
            logger.error(traceback.format_exc())
            self.samples_label.setText("--")
            self.patterns_label.setText("--")
            self.recommendation_accuracy_label.setText("--/未评估")
            self.last_update_label.setText("加载失败(陈旧值已清)")
            self.overall_progress.setValue(0)
            self.preference_progress.setValue(0)
            self.pattern_progress.setValue(0)
            self.insights_text.setText(f"加载数据失败: {str(e)}")

    def on_learning_mode_changed(self, mode_text: str):
        """修复：处理学习模式切换"""
        try:
            # 映射UI文本到后端模式
            mode_map = {
                "自动学习": "auto",
                "手动学习": "manual",
                "暂停学习": "paused"
            }

            mode = mode_map.get(mode_text, "auto")
            enabled = mode != "paused"

            # 修复：通过UI适配器设置学习模式
            if self.ui_adapter and hasattr(self.ui_adapter, 'set_learning_mode'):
                try:
                    success = self.ui_adapter.set_learning_mode(mode, enabled)
                    if success:
                        logger.info(f"学习模式已切换为: {mode_text}")
                    else:
                        logger.warning(f"切换学习模式失败: {mode_text}")
                except Exception as e:
                    logger.warning(f"通过UI适配器设置学习模式失败: {e}")
            elif self.user_behavior_learner and hasattr(self.user_behavior_learner, 'set_learning_mode'):
                try:
                    self.user_behavior_learner.set_learning_mode(mode, enabled)
                    logger.info(f"学习模式已切换为: {mode_text}")
                except Exception as e:
                    logger.warning(f"设置学习模式失败: {e}")
        except Exception as e:
            logger.error(f"处理学习模式切换失败: {e}")

    def _on_retention_changed(self, days: int):
        """修复：处理数据保留期更改"""
        try:
            logger.info(f"数据保留期设置为: {days}天")
            # 注意：实际应用需要后端UserBehaviorLearner支持set_retention_period方法
            # 当前版本仅记录日志，实际应用需要后端实现
            if self.user_behavior_learner and hasattr(self.user_behavior_learner, 'set_retention_period'):
                try:
                    self.user_behavior_learner.set_retention_period(days)
                    logger.info(f"数据保留期已更新为: {days}天")
                except Exception as e:
                    logger.warning(f"设置数据保留期失败: {e}")
        except Exception as e:
            logger.error(f"处理数据保留期更改失败: {e}")


class AIFeaturesControlPanel(QWidget):
    """AI功能控制面板主组件"""

    def __init__(self, ui_adapter=None, parent=None):
        super().__init__(parent)
        self.ui_adapter = ui_adapter
        self.ai_prediction_service = None

        # 初始化适配器
        if CORE_AVAILABLE:
            try:
                if self.ui_adapter is None:
                    self.ui_adapter = get_ui_adapter()
            except Exception as e:
                logger.warning(f"UI适配器初始化失败: {e}")

        # 初始化AI预测服务
        self._init_ai_prediction_service()

        self.setup_ui()
        self.setup_connections()
        if not self.ai_master_switch.isChecked():
            self.on_ai_master_switch_toggled(False)

    def _init_ai_prediction_service(self):
        """初始化AI预测服务（容器未注册时懒注册）"""
        self.ai_prediction_service = _resolve_ai_prediction_service()

    def setup_ui(self):
        """设置UI"""
        layout = QVBoxLayout(self)

        # 标题区域
        title_layout = QHBoxLayout()

        title_label = QLabel("AI功能控制面板")
        title_label.setStyleSheet("""
            QLabel {
                font-size: 18px;
                font-weight: bold;
                color: #2c3e50;
                padding: 10px;
            }
        """)
        title_layout.addWidget(title_label)

        title_layout.addStretch()

        # AI总开关
        self.ai_master_switch = QCheckBox("启用AI功能")
        # strict_bool 显示:存量 'false' 字符串不得显启用
        self.ai_master_switch.setChecked(
            __import__('core.bool_parsing', fromlist=['strict_bool']).strict_bool(
                QSettings("FactorWeave", "AI").value("master_enabled", True),
                default=True))
        self.ai_master_switch.setStyleSheet("""
            QCheckBox {
                font-size: 14px;
                font-weight: bold;
            }
        """)
        title_layout.addWidget(self.ai_master_switch)

        layout.addLayout(title_layout)

        # 创建选项卡
        self.tab_widget = QTabWidget()

        # 修复：传递ui_adapter给所有子组件
        # AI状态监控选项卡
        status_tab = AIStatusWidget(ui_adapter=self.ui_adapter)
        self.tab_widget.addTab(status_tab, "状态监控")

        # 预测结果展示选项卡
        prediction_tab = PredictionDisplayWidget(ui_adapter=self.ui_adapter)
        self.tab_widget.addTab(prediction_tab, "预测结果")

        # 用户行为学习选项卡
        behavior_tab = UserBehaviorWidget(ui_adapter=self.ui_adapter)
        self.tab_widget.addTab(behavior_tab, "🧠 行为学习")

        # 配置推荐选项卡
        recommendation_tab = self.create_recommendation_tab()
        self.tab_widget.addTab(recommendation_tab, "智能推荐")

        # AI选股策略管理选项卡
        strategy_tab = self.create_strategy_management_tab()
        self.tab_widget.addTab(strategy_tab, "策略管理")

        # AI缓存配置选项卡
        cache_config_tab = self.create_cache_config_tab()
        self.tab_widget.addTab(cache_config_tab, "⚙️ 缓存配置")

        layout.addWidget(self.tab_widget)

        # 保存引用
        self.status_widget = status_tab
        self.prediction_widget = prediction_tab
        self.behavior_widget = behavior_tab

    def create_recommendation_tab(self) -> QWidget:
        """修复：创建配置推荐选项卡（连接真实推荐引擎）"""
        widget = QWidget()
        layout = QVBoxLayout(widget)

        # 推荐控制区域
        control_group = QGroupBox("🎛️ 推荐控制")
        control_layout = QHBoxLayout(control_group)

        # 推荐类型
        control_layout.addWidget(QLabel("推荐类型:"))
        self.recommendation_type_combo = QComboBox()
        self.recommendation_type_combo.addItems([
            "参数优化", "性能调优", "资源配置", "调度策略", "数据源选择"
        ])
        control_layout.addWidget(self.recommendation_type_combo)

        # 获取推荐按钮
        get_recommendations_btn = QPushButton("获取推荐")
        get_recommendations_btn.clicked.connect(self.get_recommendations)
        control_layout.addWidget(get_recommendations_btn)

        control_layout.addStretch()

        layout.addWidget(control_group)

        # 推荐结果区域
        results_group = QGroupBox("[INFO] 推荐结果")
        results_layout = QVBoxLayout(results_group)

        # 修复：使用QTextEdit显示推荐结果（支持多行文本）
        self.recommendations_text = QTextEdit()
        self.recommendations_text.setReadOnly(True)
        self.recommendations_text.setText("点击'获取推荐'按钮获取智能配置推荐")
        results_layout.addWidget(self.recommendations_text)

        # 推荐操作按钮
        actions_layout = QHBoxLayout()

        apply_all_btn = QPushButton("应用全部")
        apply_all_btn.clicked.connect(lambda: self.apply_recommendations(apply_all=True))
        actions_layout.addWidget(apply_all_btn)

        # 修复：当前只有一个推荐，"应用选中"暂时禁用或提示
        apply_selected_btn = QPushButton("应用选中")
        apply_selected_btn.setToolTip("当前版本仅支持应用全部推荐")
        apply_selected_btn.clicked.connect(lambda: QMessageBox.information(
            self, "提示", "当前版本仅支持应用全部推荐。\n\n"
            "如果有多个推荐，将应用所有推荐配置。"
        ))
        actions_layout.addWidget(apply_selected_btn)

        ignore_btn = QPushButton("忽略推荐")
        ignore_btn.clicked.connect(self.ignore_recommendations)
        actions_layout.addWidget(ignore_btn)

        actions_layout.addStretch()

        results_layout.addLayout(actions_layout)

        layout.addWidget(results_group)

        # 修复：初始化推荐引擎
        self.config_recommendation_engine = None
        if CORE_AVAILABLE:
            try:
                self.config_recommendation_engine = ConfigRecommendationEngine()
                logger.info("配置推荐引擎初始化成功")
            except Exception as e:
                logger.warning(f"配置推荐引擎初始化失败: {e}")

        # 保存当前推荐列表
        self.current_recommendations = []

        return widget

    def create_cache_config_tab(self) -> QWidget:
        """创建AI缓存配置选项卡"""
        widget = QWidget()
        layout = QVBoxLayout(widget)

        # 缓存配置说明
        info_group = QGroupBox("💾 AI预测缓存配置")
        info_layout = QVBoxLayout(info_group)

        info_text = QLabel(
            "配置AI预测结果的缓存策略：\n"
            "• 启用缓存：开启后可重复使用相同数据的预测结果\n"
            "• 缓存有效期：预测结果的有效时间（秒）\n"
            "• 最大缓存条目：缓存的最大数量"
        )
        info_text.setWordWrap(True)
        info_layout.addWidget(info_text)

        layout.addWidget(info_group)

        # 缓存开关
        cache_switch_group = QGroupBox("缓存开关")
        cache_switch_layout = QHBoxLayout(cache_switch_group)

        self.ai_cache_enabled_check = QCheckBox("启用AI预测缓存")
        self.ai_cache_enabled_check.setChecked(True)
        self.ai_cache_enabled_check.setStyleSheet("""
            QCheckBox {
                font-size: 14px;
                font-weight: bold;
            }
        """)
        cache_switch_layout.addWidget(self.ai_cache_enabled_check)
        cache_switch_layout.addStretch()

        layout.addWidget(cache_switch_group)

        # 缓存参数配置
        params_group = QGroupBox("缓存参数")
        params_layout = QFormLayout(params_group)

        self.ai_cache_ttl_spin = QSpinBox()
        self.ai_cache_ttl_spin.setRange(60, 3600)
        self.ai_cache_ttl_spin.setValue(300)
        self.ai_cache_ttl_spin.setSuffix(" 秒")
        params_layout.addRow("缓存有效期:", self.ai_cache_ttl_spin)

        self.ai_cache_max_size_spin = QSpinBox()
        self.ai_cache_max_size_spin.setRange(100, 10000)
        self.ai_cache_max_size_spin.setValue(1000)
        params_layout.addRow("最大缓存条目:", self.ai_cache_max_size_spin)

        layout.addWidget(params_group)

        # 缓存统计
        stats_group = QGroupBox("缓存统计")
        stats_layout = QGridLayout(stats_group)

        self.ai_cache_hits_label = QLabel("0")
        self.ai_cache_misses_label = QLabel("0")
        self.ai_cache_size_label = QLabel("0")
        self.ai_cache_hit_rate_label = QLabel("--")

        stats_layout.addWidget(QLabel("命中次数:"), 0, 0)
        stats_layout.addWidget(self.ai_cache_hits_label, 0, 1)
        stats_layout.addWidget(QLabel("未命中次数:"), 1, 0)
        stats_layout.addWidget(self.ai_cache_misses_label, 1, 1)
        stats_layout.addWidget(QLabel("当前条目:"), 2, 0)
        stats_layout.addWidget(self.ai_cache_size_label, 2, 1)
        stats_layout.addWidget(QLabel("命中率:"), 3, 0)
        stats_layout.addWidget(self.ai_cache_hit_rate_label, 3, 1)

        layout.addWidget(stats_group)

        # 按钮区域
        button_layout = QHBoxLayout()

        apply_cache_btn = QPushButton("应用配置")
        apply_cache_btn.setMinimumHeight(40)
        apply_cache_btn.setStyleSheet("""
            QPushButton {
                font-size: 14px;
                font-weight: bold;
                background-color: #27ae60;
                color: white;
                border: none;
                border-radius: 5px;
                padding: 8px;
            }
            QPushButton:hover {
                background-color: #219a52;
            }
        """)
        apply_cache_btn.clicked.connect(self.apply_ai_cache_config)
        button_layout.addWidget(apply_cache_btn)

        clear_cache_btn = QPushButton("清理缓存")
        clear_cache_btn.setMinimumHeight(40)
        clear_cache_btn.setStyleSheet("""
            QPushButton {
                font-size: 14px;
                font-weight: bold;
                background-color: #e74c3c;
                color: white;
                border: none;
                border-radius: 5px;
                padding: 8px;
            }
            QPushButton:hover {
                background-color: #c0392b;
            }
        """)
        clear_cache_btn.clicked.connect(self.clear_ai_cache)
        button_layout.addWidget(clear_cache_btn)

        refresh_stats_btn = QPushButton("刷新统计")
        refresh_stats_btn.setMinimumHeight(40)
        refresh_stats_btn.clicked.connect(self.refresh_ai_cache_stats)
        button_layout.addWidget(refresh_stats_btn)

        layout.addLayout(button_layout)

        # 初始化时加载当前配置
        self.load_ai_cache_config()

        return widget

    def load_ai_cache_config(self):
        """加载AI缓存配置"""
        try:
            if self.ai_prediction_service:
                cache_config = getattr(self.ai_prediction_service, 'cache_config', None)
                if cache_config:
                    self.ai_cache_enabled_check.setChecked(__import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(cache_config.get('enable_cache', True),True))
                    self.ai_cache_ttl_spin.setValue(cache_config.get('cache_ttl', 300))
                    self.ai_cache_max_size_spin.setValue(cache_config.get('max_cache_size', 1000))

            self.refresh_ai_cache_stats()

        except Exception as e:
            logger.warning(f"加载AI缓存配置失败: {e}")

    def apply_ai_cache_config(self):
        """应用AI缓存配置"""
        try:
            if not self.ai_prediction_service:
                QMessageBox.warning(self, "警告", "AI预测服务未初始化")
                return

            new_config = {
                'enable_cache': self.ai_cache_enabled_check.isChecked(),
                'cache_ttl': self.ai_cache_ttl_spin.value(),
                'max_cache_size': self.ai_cache_max_size_spin.value()
            }

            self.ai_prediction_service.cache_config = new_config

            QMessageBox.information(self, "成功", "AI缓存配置已应用")
            logger.info(f"AI缓存配置已更新: {new_config}")

            self.refresh_ai_cache_stats()

        except Exception as e:
            show_user_error(self, "错误", e, context='应用配置失败:', level='critical')
            logger.error(f"应用AI缓存配置失败: {e}")

    def clear_ai_cache(self):
        """清理AI缓存"""
        try:
            if self.ai_prediction_service:
                self.ai_prediction_service.clear_cache()
                QMessageBox.information(self, "成功", "AI缓存已清理")
                logger.info("AI预测缓存已清理")
                self.refresh_ai_cache_stats()
            else:
                QMessageBox.warning(self, "警告", "AI预测服务未初始化")

        except Exception as e:
            show_user_error(self, "错误", e, context='清理缓存失败:', level='critical')
            logger.error(f"清理AI缓存失败: {e}")

    def refresh_ai_cache_stats(self):
        """刷新AI缓存统计"""
        try:
            if self.ai_prediction_service:
                def _cnt_attr(_name):
                    _v = getattr(self.ai_prediction_service, _name, None)
                    return _v if isinstance(_v, int) and not isinstance(_v, bool) and _v >= 0 else None
                cache_hits = _cnt_attr('_cache_hits')
                cache_misses = _cnt_attr('_cache_misses')
                _pc = getattr(self.ai_prediction_service, '_predictions_cache', None)
                cache_size = len(_pc) if isinstance(_pc, dict) else None

                total = (cache_hits + cache_misses) if cache_hits is not None and cache_misses is not None else 0
                self.ai_cache_hits_label.setText(str(cache_hits) if cache_hits is not None else "--")
                self.ai_cache_misses_label.setText(str(cache_misses) if cache_misses is not None else "--")
                self.ai_cache_size_label.setText(str(cache_size) if cache_size is not None else "--")
                # 零样本命中率未知,不得假零
                self.ai_cache_hit_rate_label.setText(
                    f"{cache_hits / total * 100:.1f}%" if total > 0 else "--")

        except Exception as e:
            logger.warning(f"刷新AI缓存统计失败: {e}")

    def create_strategy_management_tab(self) -> QWidget:
        """创建AI选股策略管理选项卡"""
        widget = QWidget()
        layout = QVBoxLayout(widget)

        # 策略管理说明
        info_group = QGroupBox("策略管理说明")
        info_layout = QVBoxLayout(info_group)

        info_text = QLabel(
            "AI选股策略管理提供完整的策略生命周期管理功能：\n"
            "• 创建策略：从模板创建或创建空白策略\n"
            "• 编辑策略：修改策略参数、权重和风险配置\n"
            "• 复制策略：基于现有策略快速创建新策略\n"
            "• 删除策略：删除不需要的策略\n"
            "• 验证配置：自动验证策略配置的正确性"
        )
        info_text.setWordWrap(True)
        info_layout.addWidget(info_text)

        layout.addWidget(info_group)

        # 打开策略管理对话框按钮
        button_layout = QHBoxLayout()

        open_strategy_dialog_btn = QPushButton("打开策略管理器")
        open_strategy_dialog_btn.setMinimumHeight(50)
        open_strategy_dialog_btn.setStyleSheet("""
            QPushButton {
                font-size: 16px;
                font-weight: bold;
                background-color: #3498db;
                color: white;
                border: none;
                border-radius: 5px;
                padding: 10px;
            }
            QPushButton:hover {
                background-color: #2980b9;
            }
            QPushButton:pressed {
                background-color: #21618c;
            }
        """)
        open_strategy_dialog_btn.clicked.connect(self.open_strategy_management_dialog)
        button_layout.addWidget(open_strategy_dialog_btn)

        layout.addLayout(button_layout)

        # 当前策略信息
        current_strategy_group = QGroupBox("当前策略")
        current_strategy_layout = QFormLayout(current_strategy_group)

        self.current_strategy_id_label = QLabel("未选择")
        self.current_strategy_name_label = QLabel("未选择")
        self.current_strategy_type_label = QLabel("未选择")
        self.current_strategy_status_label = QLabel("未选择")

        current_strategy_layout.addRow("策略ID:", self.current_strategy_id_label)
        current_strategy_layout.addRow("策略名称:", self.current_strategy_name_label)
        current_strategy_layout.addRow("策略类型:", self.current_strategy_type_label)
        current_strategy_layout.addRow("策略状态:", self.current_strategy_status_label)

        layout.addWidget(current_strategy_group)

        # 策略统计信息
        stats_group = QGroupBox("策略统计")
        stats_layout = QGridLayout(stats_group)

        self.total_strategies_label = QLabel("0")
        self.active_strategies_label = QLabel("0")
        self.inactive_strategies_label = QLabel("0")

        stats_layout.addWidget(QLabel("总策略数:"), 0, 0)
        stats_layout.addWidget(self.total_strategies_label, 0, 1)
        stats_layout.addWidget(QLabel("活跃策略:"), 1, 0)
        stats_layout.addWidget(self.active_strategies_label, 1, 1)
        stats_layout.addWidget(QLabel("非活跃策略:"), 2, 0)
        stats_layout.addWidget(self.inactive_strategies_label, 2, 1)

        layout.addWidget(stats_group)

        # 刷新统计信息
        self.refresh_strategy_stats()

        return widget

    def open_strategy_management_dialog(self):
        """打开策略管理对话框"""
        try:
            from gui.dialogs.strategy_manager_dialog import StrategyManagerDialog

            # ui_adapter 无 database_service 属性（2026-12-27 实测直取抛
            # AttributeError）；优先适配器上的（若有），否则懒注册解析
            db_service = getattr(self.ui_adapter, 'database_service', None) \
                or _resolve_database_service()
            dialog = StrategyManagerDialog(self, database_service=db_service)
            dialog.strategy_selected.connect(self.on_strategy_selected)
            dialog.strategy_updated.connect(self.on_strategy_updated)
            dialog.exec_()

        except Exception as e:
            show_user_error(self, "错误", e, context='打开策略管理对话框失败:', level='critical')
            if logger:
                logger.error(f"打开策略管理对话框失败: {e}")

    def on_strategy_selected(self, strategy_id: str):
        """策略选择事件处理"""
        try:
            db_service = getattr(self.ui_adapter, 'database_service', None) \
                or _resolve_database_service()
            if db_service:
                strategy = db_service.get_ai_strategy(strategy_id)
                if strategy:
                    self.current_strategy_id_label.setText(strategy.get('id', ''))
                    self.current_strategy_name_label.setText(strategy.get('name', ''))
                    self.current_strategy_type_label.setText(strategy.get('strategy_type', ''))
                    self.current_strategy_status_label.setText(strategy.get('status', ''))

            self.refresh_strategy_stats()

        except Exception as e:
            if logger:
                logger.error(f"处理策略选择事件失败: {e}")

    def on_strategy_updated(self, strategy_id: str):
        """策略更新事件处理"""
        self.refresh_strategy_stats()

    def refresh_strategy_stats(self):
        """刷新策略统计信息"""
        try:
            db_service = getattr(self.ui_adapter, 'database_service', None) \
                or _resolve_database_service()
            if db_service:
                strategies = db_service.get_all_ai_strategies()

                total = len(strategies)
                active = sum(1 for s in strategies if s.get('status') == 'active')
                inactive = total - active

                self.total_strategies_label.setText(str(total))
                self.active_strategies_label.setText(str(active))
                self.inactive_strategies_label.setText(str(inactive))
            else:
                # 数据库服务不可用时明示，不留假 0
                self.total_strategies_label.setText("服务不可用")
                self.active_strategies_label.setText("-")
                self.inactive_strategies_label.setText("-")

        except Exception as e:
            if logger:
                logger.error(f"刷新策略统计信息失败: {e}")
            self.total_strategies_label.setText("读取失败")

    def get_recommendations(self):
        """修复：获取配置推荐（连接真实推荐引擎）"""
        try:
            if not self.config_recommendation_engine:
                QMessageBox.warning(self, "服务不可用", "配置推荐引擎不可用")
                return

            recommendation_type = self.recommendation_type_combo.currentText()

            # 修复：获取当前任务配置（从UI适配器）
            task_config = None
            default_config_created = False
            if self.ui_adapter:
                try:
                    if hasattr(self.ui_adapter, 'get_current_task_config'):
                        task_config = self.ui_adapter.get_current_task_config()
                        # 检查返回的是否为ImportTaskConfig对象
                        if task_config is not None:
                            from core.importdata.import_config_manager import ImportTaskConfig
                            if not isinstance(task_config, ImportTaskConfig):
                                logger.warning(f"get_current_task_config返回的不是ImportTaskConfig对象: {type(task_config)}")
                                task_config = None
                except Exception as e:
                    logger.warning(f"获取任务配置失败: {e}")

            # 修复：如果没有任务配置，使用默认配置
            if not task_config:
                from core.importdata.import_config_manager import ImportTaskConfig, DataFrequency, ImportMode
                task_config = ImportTaskConfig(
                    task_id="recommendation_query",
                    name="推荐查询",
                    symbols=[],
                    data_source="akshare",
                    asset_type="stock_a",
                    data_type="K线数据",
                    frequency=DataFrequency.DAILY,
                    mode=ImportMode.MANUAL,
                    batch_size=100,
                    max_workers=4
                )
                default_config_created = True
                logger.info("使用默认任务配置进行推荐查询")

            # 修复：调用真实推荐引擎（使用recommend_config方法）
            from core.ai.config_recommendation_engine import RecommendationStrategy, OptimizationObjective

            # 根据推荐类型选择策略
            strategy_map = {
                "参数优化": RecommendationStrategy.BALANCED,
                "性能调优": RecommendationStrategy.PERFORMANCE_FIRST,
                "资源配置": RecommendationStrategy.RESOURCE_EFFICIENT,
                "调度策略": RecommendationStrategy.BALANCED,
                "数据源选择": RecommendationStrategy.BALANCED
            }

            strategy = strategy_map.get(recommendation_type, RecommendationStrategy.BALANCED)

            recommendation = self.config_recommendation_engine.recommend_config(
                base_config=task_config,
                strategy=strategy,
                objective=OptimizationObjective.MAXIMIZE_SUCCESS_RATE
            )

            # 保存推荐（ConfigRecommendation对象）
            self.current_recommendations = [recommendation] if recommendation else []

            # 修复：格式化并显示推荐结果（正确处理ConfigRecommendation对象）
            if recommendation:
                result_lines = ["当前推荐配置：\n"]

                # recommended_config 实际为 Dict（引擎定义 Dict[str, Any]），
                # 此前按对象属性访问抛 AttributeError（2026-12-27 实测）
                rec_config = recommendation.recommended_config
                def _cfg(key, default=None):
                    if isinstance(rec_config, dict):
                        return rec_config.get(key, default)
                    return getattr(rec_config, key, default)
                confidence = _valid_confidence(recommendation.confidence_score)
                _conf_text = f"{confidence:.3f}" if confidence is not None else "--"
                expected_perf = recommendation.expected_performance
                rationale = recommendation.optimization_rationale

                if expected_perf and (__import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(expected_perf.get('is_default'))
                                      or str(expected_perf.get('source', '')).startswith('default')):
                    result_lines.append("⚠️ 预期指标为经验估算（默认先验，非模型预测）\n")
                # 添加：检查推荐是否基于真实数据（基于置信度判断）
                if confidence is not None and confidence < 0.3:
                    result_lines.append("⚠️ 注意：此推荐基于有限的历史数据，未校准评分较低。建议在测试环境验证后再应用。\n")

                changes_count = 0

                # 批处理大小推荐
                if _cfg('batch_size') != task_config.batch_size:
                    changes_count += 1
                    result_lines.append(f"{changes_count}. 批处理大小优化")
                    result_lines.append(f"   • 建议值: {_cfg('batch_size')} (当前: {task_config.batch_size})")
                    _thr = expected_perf.get('throughput') if isinstance(expected_perf, dict) else None
                    if isinstance(_thr, (int, float)) and not isinstance(_thr, bool) and _thr == _thr and abs(_thr) != float('inf'):
                        result_lines.append(f"   • 预期吞吐量: {_thr:.2f}")
                    result_lines.append(f"   • 未校准评分: {_conf_text}\n")

                # 工作线程数推荐
                if _cfg('max_workers') != task_config.max_workers:
                    changes_count += 1
                    result_lines.append(f"{changes_count}. 工作线程数调整")
                    result_lines.append(f"   • 建议值: {_cfg('max_workers')} (当前: {task_config.max_workers})")
                    _et = expected_perf.get('execution_time') if isinstance(expected_perf, dict) else None
                    if isinstance(_et, (int, float)) and not isinstance(_et, bool) and _et == _et and abs(_et) != float('inf'):
                        result_lines.append(f"   • 预期执行时间: {_et:.2f}秒")
                    result_lines.append(f"   • 未校准评分: {_conf_text}\n")

                # 数据源推荐
                if _cfg('data_source') != task_config.data_source:
                    changes_count += 1
                    result_lines.append(f"{changes_count}. 数据源选择")
                    result_lines.append(f"   • 推荐: {_cfg('data_source')} (当前: {task_config.data_source})")
                    result_lines.append(f"   • 未校准评分: {_conf_text}\n")

                # 成功率预测
                def _rate_text(_v):
                    return (f"{_v:.1%}" if isinstance(_v, (int, float))
                            and not isinstance(_v, bool) and _v == _v
                            and abs(_v) != float('inf') and 0.0 <= _v <= 1.0 else "--")
                if isinstance(expected_perf, dict) and ('success_rate' in expected_perf or 'error_rate' in expected_perf):
                    result_lines.append(f"\n预期性能指标:")
                    if 'success_rate' in expected_perf:
                        result_lines.append(f"   • 成功率: {_rate_text(expected_perf.get('success_rate'))}")
                    if 'error_rate' in expected_perf:
                        result_lines.append(f"   • 错误率: {_rate_text(expected_perf.get('error_rate'))}")

                # 显示推荐理由
                if rationale:
                    result_lines.append(f"\n推荐理由:\n{rationale}")

                # 显示风险评估
                if recommendation.risk_assessment:
                    result_lines.append(f"\n风险评估:")
                    for risk_name, risk_value in recommendation.risk_assessment.items():
                        _rv = (f"{risk_value:.2f}" if isinstance(risk_value, (int, float))
                               and not isinstance(risk_value, bool) and risk_value == risk_value
                               and abs(risk_value) != float('inf') else "--")
                        result_lines.append(f"   • {risk_name}: {_rv}")

                if changes_count == 0:
                    if default_config_created:
                        result_lines.append("\n注意: 当前使用默认配置，建议先创建或选择一个任务配置以获得更准确的推荐")
                    else:
                        result_lines.append("暂无优化建议，当前配置已是最优")

                self.recommendations_text.setText("\n".join(result_lines))
            else:
                if default_config_created:
                    self.recommendations_text.setText(
                        "暂无推荐配置。\n\n注意: 当前使用默认配置，建议先创建或选择一个任务配置以获得更准确的推荐。"
                    )
                else:
                    self.recommendations_text.setText("暂无推荐配置，请检查任务配置或历史数据")

        except Exception as e:
            logger.error(f"获取推荐失败: {e}")
            import traceback
            logger.error(traceback.format_exc())
            show_user_error(self, "获取推荐失败", e, context='获取配置推荐时发生错误:', level='critical')

    def apply_recommendations(self, apply_all: bool = True):
        """修复：应用推荐配置"""
        try:
            if not self.current_recommendations:
                QMessageBox.warning(self, "无推荐", "没有可应用的推荐配置")
                return

            # 修复：当前版本仅支持应用全部推荐（apply_all参数保留以便未来扩展）
            if not apply_all:
                QMessageBox.information(
                    self, "提示",
                    "当前版本仅支持应用全部推荐。\n\n"
                    "如果有多个推荐，将应用所有推荐配置。"
                )
                # 继续执行，应用全部推荐

            # 修复：应用ConfigRecommendation对象（正确处理ImportTaskConfig）
            applied_count = 0
            for rec in self.current_recommendations:
                _rec_conf = _valid_confidence(getattr(rec, 'confidence_score', None))
                if __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(getattr(rec, 'degraded', False)) or _rec_conf is None or _rec_conf == 0:
                    logger.warning("降级/零置信/越界置信推荐不自动应用")
                    continue
                try:
                    # 修复：rec是ConfigRecommendation对象，recommended_config是ImportTaskConfig对象
                    rec_config = rec.recommended_config
                    def _cfg(key, default=None, _c=rec_config):
                        if isinstance(_c, dict):
                            return _c.get(key, default)
                        return getattr(_c, key, default)

                    # 修复：通过UI适配器应用推荐配置
                    if self.ui_adapter:
                        # 尝试应用整个配置
                        if hasattr(self.ui_adapter, 'apply_task_config'):
                            try:
                                # 将ImportTaskConfig转换为字典
                                # 推荐只是变更集:缺失字段不得以None污染完整配置
                                config_dict = {k: _cfg(k) for k in
                                    ('task_id','name','symbols','data_source','asset_type',
                                     'data_type','frequency','mode','batch_size','max_workers')
                                    if _cfg(k) is not None}
                                if not ({'batch_size','max_workers'} & config_dict.keys()):
                                    raise ValueError('推荐无可应用的变更字段')
                                success = self.ui_adapter.apply_task_config(config_dict)
                                if success:
                                    applied_count += 1
                                    logger.info(f"已应用推荐配置: {_cfg('task_id')}")
                            except Exception as e:
                                logger.warning(f"应用任务配置失败: {e}，尝试更新当前配置")
                                # 降级：尝试更新当前配置
                                if hasattr(self.ui_adapter, 'update_task_config'):
                                    try:
                                        current_config = None
                                        if hasattr(self.ui_adapter, 'get_current_task_config'):
                                            current_config = self.ui_adapter.get_current_task_config()

                                        if current_config:
                                            # 修复：检查current_config是否为ImportTaskConfig对象
                                            from core.importdata.import_config_manager import ImportTaskConfig
                                            if isinstance(current_config, ImportTaskConfig):
                                                # 更新配置参数（rec_config是ImportTaskConfig对象）
                                                current_config.batch_size = _cfg('batch_size')
                                                current_config.max_workers = _cfg('max_workers')
                                                current_config.data_source = _cfg('data_source')

                                                success = self.ui_adapter.update_task_config(current_config)
                                                if success:
                                                    applied_count += 1
                                            else:
                                                logger.warning(f"current_config不是ImportTaskConfig对象: {type(current_config)}")
                                    except Exception as e2:
                                        logger.warning(f"更新任务配置也失败: {e2}")
                                        import traceback
                                        logger.error(traceback.format_exc())
                        elif hasattr(self.ui_adapter, 'update_task_config'):
                            # 只有update方法可用
                            try:
                                current_config = None
                                if hasattr(self.ui_adapter, 'get_current_task_config'):
                                    current_config = self.ui_adapter.get_current_task_config()

                                if current_config:
                                    # 修复：检查current_config是否为ImportTaskConfig对象
                                    from core.importdata.import_config_manager import ImportTaskConfig
                                    if isinstance(current_config, ImportTaskConfig):
                                        # 更新配置参数
                                        current_config.batch_size = _cfg('batch_size')
                                        current_config.max_workers = _cfg('max_workers')
                                        current_config.data_source = _cfg('data_source')

                                        success = self.ui_adapter.update_task_config(current_config)
                                        if success:
                                            applied_count += 1
                                    else:
                                        logger.warning(f"current_config不是ImportTaskConfig对象: {type(current_config)}")
                                        # 尝试将rec_config转换为字典并应用
                                        try:
                                            config_dict = {
                                                'batch_size': _cfg('batch_size'),
                                                'max_workers': _cfg('max_workers'),
                                                'data_source': _cfg('data_source')
                                            }
                                            # 如果current_config是字典，直接更新
                                            if isinstance(current_config, dict):
                                                current_config.update(config_dict)
                                                success = self.ui_adapter.update_task_config(current_config)
                                                if success:
                                                    applied_count += 1
                                        except Exception as e3:
                                            logger.warning(f"尝试字典方式更新配置也失败: {e3}")
                            except Exception as e:
                                logger.warning(f"更新任务配置失败: {e}")
                                import traceback
                                logger.error(traceback.format_exc())
                    else:
                        # 无UI适配器即未真正应用，不计入成功（此前假成功）
                        logger.warning("推荐配置未应用：UI适配器不可用")

                except Exception as e:
                    logger.warning(f"应用推荐失败: {e}")
                    import traceback
                    logger.error(traceback.format_exc())

            if applied_count > 0:
                QMessageBox.information(self, "应用成功", f"已成功应用 {applied_count} 个推荐配置")
                # 刷新推荐显示
                self.get_recommendations()
            else:
                QMessageBox.warning(self, "应用失败", "未能应用任何推荐配置，请检查UI适配器是否可用")

        except Exception as e:
            logger.error(f"应用推荐失败: {e}")
            import traceback
            logger.error(traceback.format_exc())
            show_user_error(self, "应用失败", e, context='应用推荐配置时发生错误:', level='critical')

    def ignore_recommendations(self):
        """修复：忽略推荐"""
        self.current_recommendations = []
        self.recommendations_text.setText("推荐已被忽略")
        logger.info("用户忽略了配置推荐")

    def setup_connections(self):
        """设置信号连接"""
        self.ai_master_switch.toggled.connect(self.on_ai_master_switch_toggled)


    def on_ai_master_switch_toggled(self, enabled: bool):
        QSettings("FactorWeave", "AI").setValue("master_enabled", bool(enabled))
        self.tab_widget.setEnabled(enabled)
        # 总开关真正停/启子组件定时器（此前关了仍每5/10秒刷新）
        for timer in self.findChildren(QTimer):
            if enabled:
                if not timer.isActive():
                    timer.start()
            else:
                timer.stop()
        if enabled:
            for name in ('status_widget', 'prediction_widget', 'behavior_widget'):
                w = getattr(self, name, None)
                if w is not None and hasattr(w, 'initialize_services'):
                    w.initialize_services()
            if hasattr(self, 'status_widget'):
                self.status_widget.load_real_models()
            if hasattr(self, 'behavior_widget') and hasattr(self.behavior_widget, 'load_real_data'):
                self.behavior_widget.load_real_data()
        if self.ui_adapter:
            try:
                if hasattr(self.ui_adapter, 'set_ai_enabled'):
                    self.ui_adapter.set_ai_enabled(enabled)
                elif hasattr(self.ui_adapter, 'enable_ai_features'):
                    self.ui_adapter.enable_ai_features(enabled)
            except Exception as e:
                logger.warning(f"通过适配器控制AI服务失败: {e}") if logger else None


if __name__ == "__main__":
    app = QApplication(sys.argv)

    # 设置应用样式
    app.setStyleSheet("""
        QGroupBox {
            font-weight: bold;
            border: 2px solid #bdc3c7;
            border-radius: 8px;
            margin-top: 1ex;
            padding-top: 12px;
            background-color: #ffffff;
        }
        QGroupBox::title {
            subcontrol-origin: margin;
            left: 15px;
            padding: 0 8px 0 8px;
            color: #2c3e50;
        }
        QPushButton {
            background-color: #3498db;
            color: white;
            border: none;
            border-radius: 6px;
            padding: 8px 16px;
            font-weight: bold;
            min-width: 100px;
        }
        QPushButton:hover {
            background-color: #2980b9;
        }
        QPushButton:pressed {
            background-color: #21618c;
        }
        QTabWidget::pane {
            border: 1px solid #bdc3c7;
            border-radius: 6px;
            background-color: #ffffff;
        }
        QTabBar::tab {
            background-color: #ecf0f1;
            border: 1px solid #bdc3c7;
            border-bottom: none;
            border-radius: 6px 6px 0 0;
            padding: 8px 16px;
            margin-right: 2px;
        }
        QTabBar::tab:selected {
            background-color: #3498db;
            color: white;
        }
        QProgressBar {
            border: 2px solid #bdc3c7;
            border-radius: 6px;
            text-align: center;
            font-weight: bold;
        }
        QProgressBar::chunk {
            background-color: #3498db;
            border-radius: 4px;
        }
    """)

    # 创建主窗口
    widget = AIFeaturesControlPanel()
    widget.setWindowTitle("AI功能控制面板")
    widget.resize(1000, 700)
    widget.show()

    sys.exit(app.exec_())
