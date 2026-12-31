from loguru import logger
"""
中间面板

负责显示K线图、技术指标图表等核心图表功能。
使用统一图表服务提供高性能图表渲染。
"""

from typing import Dict, Any, Optional, List, TYPE_CHECKING
import numpy as np
from datetime import datetime, timedelta
import time  # Added for loading time tracking
import pandas as pd

from PyQt5.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QComboBox,
    QPushButton, QTabWidget, QSplitter, QFrame, QProgressBar,
    QMessageBox, QToolBar, QAction, QSpinBox, QCheckBox, QSizePolicy
)
from PyQt5.QtCore import Qt, pyqtSignal, QTimer, QThread, pyqtSlot, QDateTime, QDate, QTime
from PyQt5.QtGui import QFont, QIcon
from .base_panel import BasePanel
from core.events import StockSelectedEvent, ChartUpdateEvent, IndicatorChangedEvent, UIDataReadyEvent, MultiScreenToggleEvent, ThemeChangedEvent
from core.services.unified_chart_service import get_unified_chart_service, create_chart_widget, ChartDataLoader
from gui.widgets.chart_widget import ChartWidget  # R3: 真类在此, unified_chart_service 无此名
from core.indicators.indicators_algorithm import BUILTIN_INDICATORS
from optimization.progressive_loading_manager import get_progressive_loader, LoadingStage
from optimization.update_throttler import get_update_throttler
from core.utils.user_error import show_user_error


# 导入性能监控
try:
    from core.performance import measure_performance as monitor_performance, get_performance_monitor, PerformanceCategory
    PERFORMANCE_MONITORING = True
    logger.info("图表性能监控已启用")
except ImportError:
    PERFORMANCE_MONITORING = False

    def monitor_performance(func):
        return func  # 无监控装饰器

if TYPE_CHECKING:
    from core.services import ChartService

# 移除重复的ChartDataLoader，使用统一图表服务中的实现


class ChartCanvas(QWidget):
    """高性能图表画布 - 基于统一图表服务"""

    # 定义信号
    request_stat_dialog = pyqtSignal(tuple)  # (start_idx, end_idx)
    loading_state_changed = pyqtSignal(bool, str)  # (is_loading, message)
    loading_error = pyqtSignal(str)  # (error_message)
    loading_progress = pyqtSignal(int, str)  # (progress_percent, stage_name)

    def __init__(self, parent=None, coordinator=None):
        super().__init__(parent)

        # 创建布局
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        # 获取统一图表服务
        try:
            from core.services.unified_chart_service import get_unified_chart_service
            self.chart_service = get_unified_chart_service()
        except Exception as e:
            logger.warning(f"统一图表服务不可用: {e}")
            self.chart_service = None

        # 创建图表控件
        try:
            from core.services.unified_chart_service import create_chart_widget
            self.chart_widget = create_chart_widget(
                parent=self, chart_id="middle_panel_chart", coordinator=coordinator)

            # 检查是否是真正的ChartWidget实例，而不是错误占位符
            if not isinstance(self.chart_widget, QLabel):
                layout.addWidget(self.chart_widget)

                # 连接信号
                self.chart_widget.request_stat_dialog.connect(
                    self.request_stat_dialog.emit)
                self.chart_widget.error_occurred.connect(self._on_chart_error)

                # 添加进度信号连接
                if hasattr(self.chart_widget, 'loading_progress'):
                    self.chart_widget.loading_progress.connect(
                        self.loading_progress.emit)
            else:
                # 如果是错误占位符，创建FallbackChartWidget
                logger.warning("chart_widget是错误占位符，创建FallbackChartWidget")
                self._create_fallback_chart_widget(layout, self.chart_widget.text())
        except Exception as e:
            logger.error(f"创建图表控件失败: {e}")
            self._create_fallback_chart_widget(layout, f"图表控件创建失败: {e}")

        # 数据
        self.stock_data = None
        self.current_stock = None
        self.current_kdata = None  # 保存当前K线数据

        # 区间选择相关
        self.selection_start = None
        self.selection_end = None
        self.selecting = False

        # 加载状态
        self.is_loading = False
        self.loading_stage = 0
        self.loading_start_time = 0

        # 创建加载骨架屏
        self._create_loading_skeleton()

        # 获取渐进式加载管理器
        try:
            self.progressive_loader = get_progressive_loader()
        except Exception as e:
            logger.warning(f"渐进式加载管理器不可用: {e}")
            self.progressive_loader = None

        # 获取更新节流器
        try:
            self.update_throttler = get_update_throttler()
        except Exception as e:
            logger.warning(f"更新节流器不可用: {e}")
            self.update_throttler = None

        # 获取性能监控器
        if PERFORMANCE_MONITORING:
            try:
                self.performance_monitor = get_performance_monitor()
            except Exception as e:
                logger.warning(f"性能监控器不可用: {e}")
                self.performance_monitor = None
        else:
            self.performance_monitor = None

    def _create_loading_skeleton(self):
        """创建加载骨架屏"""
        # 骨架屏容器
        self.skeleton_frame = QFrame(self)

        self.skeleton_frame.setVisible(False)

        # 骨架屏布局
        skeleton_layout = QVBoxLayout(self.skeleton_frame)
        skeleton_layout.setAlignment(Qt.AlignCenter)

        # 标题
        self.loading_title = QLabel("正在加载图表...", self.skeleton_frame)
        self.loading_title.setAlignment(Qt.AlignCenter)
        self.loading_title.setStyleSheet(
            "font-size: 16px; font-weight: bold; color: #333;")
        skeleton_layout.addWidget(self.loading_title)

        # 加载指示器
        self.loading_indicator = QLabel("正在加载基础数据...", self.skeleton_frame)
        self.loading_indicator.setAlignment(Qt.AlignCenter)
        skeleton_layout.addWidget(self.loading_indicator)

        # 进度条
        self.loading_progress_bar = QProgressBar(self.skeleton_frame)
        self.loading_progress_bar.setRange(0, 100)
        self.loading_progress_bar.setValue(0)
        self.loading_progress_bar.setTextVisible(True)
        self.loading_progress_bar.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        skeleton_layout.addWidget(self.loading_progress_bar)

        # 阶段指示器
        self.stage_indicators = []
        stages_layout = QHBoxLayout()
        stages_layout.setAlignment(Qt.AlignCenter)
        stages_layout.setSpacing(10)

        stage_names = ["基础K线", "成交量", "基础指标", "高级指标", "装饰元素"]
        for i, name in enumerate(stage_names):
            indicator = QLabel(name)
            indicator.setStyleSheet("color: #999; font-size: 0.75em;")
            indicator.setAlignment(Qt.AlignCenter)
            indicator.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            stages_layout.addWidget(indicator)
            self.stage_indicators.append(indicator)

        skeleton_layout.addLayout(stages_layout)

        # 错误消息
        self.error_label = QLabel("", self.skeleton_frame)
        self.error_label.setStyleSheet("color: #dc3545;")
        self.error_label.setAlignment(Qt.AlignCenter)
        self.error_label.setVisible(False)
        skeleton_layout.addWidget(self.error_label)

        # 取消按钮
        self.cancel_button = QPushButton("取消加载", self.skeleton_frame)
        self.cancel_button.setStyleSheet("""
            QPushButton {
                background-color: #f8f9fa;
                border: 1px solid #ddd;
                border-radius: 3px;
                padding: 5px 10px;
                color: #666;
            }
            QPushButton:hover {
                background-color: #e9ecef;
            }
        """)
        self.cancel_button.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.cancel_button.clicked.connect(self._cancel_loading)
        skeleton_layout.addWidget(self.cancel_button, 0, Qt.AlignCenter)

        # 添加到主布局
        self.layout().addWidget(self.skeleton_frame)

        # 创建加载计时器
        self.loading_timer = QTimer(self)
        self.loading_timer.timeout.connect(self._update_loading_time)
        self.loading_time = 0

    def _create_fallback_chart_widget(self, layout, error_message):
        """创建备用图表控件，确保提供与ChartWidget相同的关键接口"""
        from PyQt5.QtWidgets import QVBoxLayout, QLabel
        from PyQt5.QtCore import pyqtSignal, Qt

        class FallbackChartWidget(QWidget):
            """当ChartWidget创建失败时使用的替代组件"""
            # 模拟ChartWidget的关键信号
            request_stat_dialog = pyqtSignal(tuple)
            error_occurred = pyqtSignal(str)
            loading_progress = pyqtSignal(int, str)

            def __init__(self, parent=None, error_message="图表控件创建失败"):
                super().__init__(parent)
                self.layout = QVBoxLayout(self)
                self.error_label = QLabel(error_message)
                self.error_label.setAlignment(Qt.AlignCenter)
                self.error_label.setStyleSheet("color: #dc3545; font-size: 14px;")
                self.layout.addWidget(self.error_label)

            def update_chart(self, data=None):
                """模拟ChartWidget的update_chart方法"""
                logger.warning(f"FallbackChartWidget.update_chart被调用，但不执行任何操作")
                pass

            def apply_theme(self):
                """模拟ChartWidget的apply_theme方法"""
                pass

            def update_basic_kdata(self, kdata):
                """模拟ChartWidget的update_basic_kdata方法"""
                pass

            def update_volume(self, kdata):
                """模拟ChartWidget的update_volume方法"""
                pass

            def update_indicators(self, kdata, indicators=None):
                """模拟ChartWidget的update_indicators方法"""
                pass

        # 创建并添加FallbackChartWidget
        fallback_widget = FallbackChartWidget(self, error_message)
        layout.addWidget(fallback_widget)
        self.chart_widget = fallback_widget

        # 连接信号
        self.chart_widget.error_occurred.connect(self._on_chart_error)

    def _setup_chart(self):
        """设置图表布局 - 使用统一图表服务"""
        pass

    @monitor_performance("chart_update")
    def update_chart(self, stock_data: Dict[str, Any]):
        """更新图表数据 - 使用统一图表服务"""
        try:
            # 🔴 性能优化P1.4：降低日志级别，减少I/O和list()转换开销
            logger.debug("=== 开始更新图表数据 ===")
            logger.debug(f"接收到的stock_data键数: {len(stock_data.keys()) if stock_data else 0}")

            self.stock_data = stock_data
            self.current_stock = stock_data.get('stock_code', '')
            # R295: 维护当前图表类型（分时图 QTimer 轮询复用；配合下方 chart_type 透传修复）
            self._current_chart_type = stock_data.get('chart_type', 'K线图')
            logger.debug(f"更新图表: {self.current_stock}")

            # 获取OHLCV数据 - 支持多种数据格式
            kline_data = stock_data.get('kline_data', stock_data.get('kdata', []))
            logger.debug(f"获取到K线数据类型: {type(kline_data)}")

            # 检查数据是否为空
            import pandas as pd
            if kline_data is None:
                logger.error("K线数据为None，无法更新图表")
                self._show_no_data_message()
                return

            # 处理不同类型的K线数据
            if isinstance(kline_data, pd.DataFrame):
                # 处理DataFrame
                if kline_data.empty:
                    logger.error("K线数据为空DataFrame，无法更新图表")
                    self._show_no_data_message()
                    return
                logger.debug(f"K线数据为DataFrame，形状: {kline_data.shape}")
                self.current_kdata = kline_data
            elif isinstance(kline_data, list):
                # 处理列表格式
                if not kline_data:
                    logger.error("K线数据为空列表，无法更新图表")
                    self._show_no_data_message()
                    return
                logger.debug(f"K线数据为列表，长度: {len(kline_data)}")
                try:
                    self.current_kdata = pd.DataFrame(kline_data)
                    if not self.current_kdata.empty and 'date' in self.current_kdata.columns:
                        self.current_kdata.set_index('date', inplace=True)
                    logger.debug(f"列表转换为DataFrame成功，形状: {self.current_kdata.shape}")
                except Exception as e:
                    logger.error(f"列表转换为DataFrame失败: {e}")
                    self._show_error_message(f"数据格式转换失败: {e}")
                    return
            elif isinstance(kline_data, dict):
                # 处理字典格式 - 改进处理逻辑
                logger.debug(f"K线数据为字典")

                # 尝试从字典中提取DataFrame
                df_data = None
                if 'data' in kline_data:
                    df_data = kline_data.get('data')
                elif 'kdata' in kline_data:
                    df_data = kline_data.get('kdata')
                elif 'kline_data' in kline_data:
                    df_data = kline_data.get('kline_data')
                else:
                    # 尝试将整个字典作为数据
                    df_data = kline_data

                if isinstance(df_data, pd.DataFrame):
                    if df_data.empty:
                        logger.error("字典中的DataFrame为空")
                        self._show_no_data_message()
                        return
                    self.current_kdata = df_data
                    logger.debug(f"从字典中获取DataFrame成功，形状: {df_data.shape}")
                elif isinstance(df_data, list) and df_data:
                    try:
                        self.current_kdata = pd.DataFrame(df_data)
                        logger.debug(f"从字典中获取列表并转换为DataFrame成功，长度: {len(df_data)}")
                    except Exception as e:
                        logger.error(f"字典中列表转换为DataFrame失败: {e}")
                        self._show_error_message(f"数据格式转换失败: {e}")
                        return
                else:
                    logger.error(f"字典中的数据格式不支持: {type(df_data)}")
                    self._show_error_message(f"不支持的数据格式: {type(df_data)}")
                    return
            else:
                logger.error(f"不支持的K线数据类型: {type(kline_data)}")
                self._show_error_message(f"不支持的数据类型: {type(kline_data)}")
                return

            # 验证最终的DataFrame
            if self.current_kdata is None or self.current_kdata.empty:
                logger.error("最终的K线数据为空，无法更新图表")
                self._show_no_data_message()
                return

            logger.info(f"数据验证通过，准备更新图表。数据形状: {self.current_kdata.shape}")

            # 修复：关键任务（K线图）立即执行，不使用渐进式加载
            # 只有非关键任务（指标、装饰）使用渐进式加载
            if self.chart_widget:
                # 转换数据格式为ChartWidget期望的格式
                chart_data = {
                    'kdata': self.current_kdata,
                    'stock_code': self.current_stock,
                    'indicators_data': stock_data.get('indicators_data', stock_data.get('indicators', {})),
                    'title': stock_data.get('stock_name', self.current_stock),
                    # R295 修复：透传图表类型（K线图/分时图/美国线/收盘价）。
                    # 原实现取 getattr(self, '_current_chart_type', 'K线图')，而 ChartCanvas
                    # 从未赋值该属性（全文件该属性仅存在于 MiddlePanel），恒为 'K线图'，
                    # 覆盖掉上层传入的分时图 chart_type（R294 分时渲染分支永远走不到）。
                    'chart_type': stock_data.get('chart_type', 'K线图')
                }
                # R279：若上层数据携带形态信号则透传（供 rendering_mixin 重绘形态标识）
                if 'pattern_signals' in stock_data:
                    chart_data['pattern_signals'] = stock_data['pattern_signals']

                # 修复：关键K线图渲染立即执行（不使用渐进式加载）
                logger.info("关键K线图渲染立即执行（不使用渐进式加载）")
                start_time = time.time()
                self.chart_widget.update_chart(chart_data)
                render_time = (time.time() - start_time) * 1000  # 转换为毫秒
                logger.info(f"K线图渲染完成，耗时: {render_time:.2f}ms")

                # 非关键任务（指标、装饰）使用渐进式加载（可选）
                # 如果指标数据存在，可以在后台渐进式加载
                indicators = stock_data.get('indicators_data', stock_data.get('indicators', {}))
                if self.progressive_loader and indicators:
                    logger.debug("非关键任务（指标）使用渐进式加载")
                    # 延迟加载指标，不阻塞K线图显示
                    # 这里可以异步加载指标，但不影响K线图显示
                    pass
            else:
                logger.warning("图表控件不可用，无法更新图表")
                self._show_error_message("图表控件不可用")
                return

            logger.info("=== 图表数据更新完成 ===")

        except Exception as e:
            logger.error(f"更新图表失败: {e}", exc_info=True)
            self._show_error_message(str(e))

    def _get_data_summary(self, data):
        """获取数据摘要信息，用于日志记录"""
        try:
            if data is None:
                return "None"
            elif isinstance(data, pd.DataFrame):
                return f"DataFrame({data.shape})"
            elif isinstance(data, list):
                return f"List(len={len(data)})"
            elif isinstance(data, dict):
                return f"Dict(keys={list(data.keys())})"
            else:
                return f"{type(data).__name__}"
        except Exception:
            return "Unknown"

    def _update_loading_time(self):
        """更新加载时间"""
        self.loading_time += 0.1
        if self.loading_time > 10:  # 超过10秒，停止计时
            self.loading_timer.stop()

    def show_loading_skeleton(self):
        """显示加载骨架屏"""
        if hasattr(self, 'skeleton_frame'):
            self.is_loading = True
            self.loading_stage = 0
            self.loading_progress_bar.setValue(0)
            self.loading_indicator.setText("正在加载数据...")
            self.error_label.setVisible(False)
            self.skeleton_frame.setVisible(True)

            # 重置阶段指示器
            for indicator in self.stage_indicators:
                indicator.setStyleSheet("color: #999; font-size: 12px;")

            # 启动加载计时器
            self.loading_time = 0
            self.loading_timer.start(100)  # 100ms更新一次
            self.loading_start_time = time.time()

            self.loading_state_changed.emit(True, "正在加载数据...")

    def hide_loading_skeleton(self):
        """隐藏加载骨架屏"""
        if hasattr(self, 'skeleton_frame'):
            self.is_loading = False
            self.skeleton_frame.setVisible(False)
            self.loading_timer.stop()

            # 记录加载时间
            if PERFORMANCE_MONITORING and self.performance_monitor:
                total_time = time.time() - self.loading_start_time
                self.performance_monitor.record_timing(
                    "chart_loading_total", total_time, PerformanceCategory.UI)

            self.loading_state_changed.emit(False, "")

    def update_loading_progress(self, progress: int, message: str = None):
        """更新加载进度"""
        if hasattr(self, 'loading_progress_bar'):
            self.loading_progress_bar.setValue(progress)
            if message:
                self.loading_indicator.setText(message)

            # 发送进度信号
            self.loading_progress.emit(progress, message or "")

            # 更新阶段指示器
            stage = min(len(self.stage_indicators) - 1, progress // 20)
            if stage >= 0:
                # 将当前阶段设为高亮
                for i, indicator in enumerate(self.stage_indicators):
                    if i < stage:
                        indicator.setStyleSheet(
                            "color: #28a745; font-size: 12px; font-weight: bold;")
                    elif i == stage:
                        indicator.setStyleSheet(
                            "color: #007bff; font-size: 12px; font-weight: bold;")
                    else:
                        indicator.setStyleSheet(
                            "color: #999; font-size: 12px;")

                self.loading_stage = stage

    def update_chart_frame(self):
        """更新图表框架（在数据加载前）"""
        if self.chart_widget and hasattr(self.chart_widget, 'update_chart_frame'):
            self.chart_widget.update_chart_frame()
        else:
            # 显示骨架屏作为替代
            self.show_loading_skeleton()

    def update_basic_kdata(self, kdata):
        """更新基础K线数据（第一阶段）"""
        if self.chart_widget and hasattr(self.chart_widget, 'update_basic_kdata'):
            self.chart_widget.update_basic_kdata(kdata)
            self.update_loading_progress(20, "正在加载K线数据...")

            # 记录性能指标
            if PERFORMANCE_MONITORING and self.performance_monitor:
                self.performance_monitor.record_timing("chart_loading_basic_kdata",
                                                       time.time() - self.loading_start_time, PerformanceCategory.UI)
        else:
            # 使用普通更新
            self.update_chart({'kdata': kdata, 'indicators_data': {}})

    def update_volume(self, kdata):
        """更新成交量数据（第二阶段）"""
        if self.chart_widget and hasattr(self.chart_widget, 'update_volume'):
            self.chart_widget.update_volume(kdata)
            self.update_loading_progress(40, "正在加载成交量数据...")

            # 记录性能指标
            if PERFORMANCE_MONITORING and self.performance_monitor:
                self.performance_monitor.record_timing("chart_loading_volume",
                                                       time.time() - self.loading_start_time, PerformanceCategory.UI)
        else:
            # 使用普通更新
            self.update_chart({'kdata': kdata, 'indicators_data': {}})

    def update_indicators(self, kdata, indicators):
        """更新指标数据（第三阶段）"""
        if self.chart_widget and hasattr(self.chart_widget, 'update_indicators'):
            self.chart_widget.update_indicators(kdata, indicators)
            self.update_loading_progress(80, "正在加载指标数据...")

            # 记录性能指标
            if PERFORMANCE_MONITORING and self.performance_monitor:
                self.performance_monitor.record_timing("chart_loading_indicators",
                                                       time.time() - self.loading_start_time, PerformanceCategory.UI)
        else:
            # 使用普通更新
            chart_data = {'kdata': kdata, 'indicators_data': {}}  # builtin指标会自动计算
            self.update_chart(chart_data)

    def _on_loading_progress(self, progress, stage_name):
        """处理加载进度更新"""
        self.update_loading_progress(progress, stage_name)

        # 完成后隐藏骨架屏
        if progress >= 100:
            QTimer.singleShot(500, self.hide_loading_skeleton)

    def _cancel_loading(self):
        """取消加载"""
        if self.chart_widget and hasattr(self.chart_widget, 'cancel_loading'):
            self.chart_widget.cancel_loading()

        self.hide_loading_skeleton()
        self._show_error_message("加载已取消")

    def show_loading_error(self, error_msg: str):
        """显示加载错误"""
        if hasattr(self, 'error_label'):
            self.error_label.setText(error_msg)
            self.error_label.setVisible(True)
            self.loading_indicator.setText("加载失败")
            self.loading_progress_bar.setStyleSheet("""
                QProgressBar::chunk {
                    background-color: #dc3545;
                }
            """)

            # 发送错误信号
            self.loading_error.emit(error_msg)

    def _show_no_data_message(self):
        """显示无数据消息"""
        if hasattr(self, 'chart_widget') and self.chart_widget:
            # 清空图表
            if hasattr(self.chart_widget, 'clear_chart'):
                self.chart_widget.clear_chart()

            # 显示无数据消息
            if hasattr(self.chart_widget, 'show_message'):
                self.chart_widget.show_message("没有可用数据")
        else:
            # 显示错误消息
            self.show_loading_error("没有可用数据")

    def _show_error_message(self, error_msg: str):
        """显示错误消息"""
        logger.error(f"图表错误: {error_msg}")

        if hasattr(self, 'chart_widget') and self.chart_widget:
            # 显示错误消息
            if hasattr(self.chart_widget, 'show_error'):
                self.chart_widget.show_error(error_msg)
            elif hasattr(self.chart_widget, 'show_message'):
                self.chart_widget.show_message(f"错误: {error_msg}")

        # 更新骨架屏
        self.show_loading_error(error_msg)

    def _show_loading_message(self):
        """显示加载消息"""
        if hasattr(self, 'chart_widget') and self.chart_widget:
            # 显示加载消息
            if hasattr(self.chart_widget, 'show_loading'):
                self.chart_widget.show_loading()
            elif hasattr(self.chart_widget, 'show_message'):
                self.chart_widget.show_message("正在加载...")

        # 显示骨架屏
        self.show_loading_skeleton()

    def _clear_error_message(self):
        """清除错误消息"""
        if hasattr(self, 'error_label'):
            self.error_label.setText("")
            self.error_label.setVisible(False)

        if hasattr(self, 'loading_progress_bar'):
            self.loading_progress_bar.setStyleSheet("""
                QProgressBar::chunk {
                    background-color: #007bff;
                }
            """)

    def _on_chart_error(self, error_msg: str):
        """处理图表错误"""
        self._show_error_message(error_msg)

class MiddlePanel(BasePanel):
    """
    中间面板
    功能：
    1. K线图显示
    2. 技术指标图表
    3. 图表控制工具
    4. 多周期切换
    """

    # R267: 内置指标集合（indicator_mixin 有专门渲染分支，其余走 talib 通用分支）
    # R282: 判组唯一来源统一引用 indicators_algorithm.BUILTIN_INDICATORS（与 left_panel 口径一致）
    _BUILTIN_INDICATORS = set(BUILTIN_INDICATORS)

    # R267: talib 指标默认参数（TA-Lib 参数名契约：timeperiod/fastperiod 等）
    _TALIB_DEFAULT_PARAMS = {
        'ADOSC': {'fastperiod': 3, 'slowperiod': 10},
        'AROON': {'timeperiod': 25},
        'AROONOSC': {'timeperiod': 25},
        'ATR': {'timeperiod': 14},
        'BBANDS': {'timeperiod': 5, 'nbdevup': 2, 'nbdevdn': 2},
        'CCI': {'timeperiod': 14},
        'CMO': {'timeperiod': 14},
        'DX': {'timeperiod': 14},
        'KAMA': {'timeperiod': 10},
        'MFI': {'timeperiod': 14},
        'NATR': {'timeperiod': 14},
        'STOCH': {'fastk_period': 5, 'slowk_period': 3, 'slowd_period': 3},
        'STOCHF': {'fastk_period': 5, 'fastd_period': 3},
        'STOCHRSI': {'timeperiod': 14, 'fastk_period': 5, 'fastd_period': 3},
        'TRANGE': {'timeperiod': 14},
        'WILLR': {'timeperiod': 14},
    }

    # R282: 内置指标列表（判组唯一来源 BUILTIN_INDICATORS，消除原 7 项硬编码；
    # CCI/OBV 不再列入内置，由 TA-Lib 动态列表提供 → 统一走 talib 组直算）
    _BUILTIN_LIST = sorted(BUILTIN_INDICATORS)

    # 定义信号
    chart_updated = pyqtSignal(str, str)  # 股票代码, 周期

    def __init__(self,
                 parent: QWidget,
                 coordinator,
                 **kwargs):
        """
        初始化中间面板

        Args:
            parent: 父窗口组件
            coordinator: 主窗口协调器
            **kwargs: 其他参数
        """
        # 通过服务容器获取图表服务
        self.chart_service = None
        if coordinator and hasattr(coordinator, 'service_container') and coordinator.service_container:
            try:
                #  正确导入并获取图表服务
                from core.services.chart_service import ChartService
                self.chart_service = coordinator.service_container.resolve(ChartService)
            except Exception as e:
                logger.warning(f"无法获取图表服务: {e}")
                self.chart_service = None

        # 当前状态
        self._current_stock_code = ''
        self._current_stock_name = ''
        self._current_period = '日线'  # 日线
        self._current_time_range = '最近1年'  # 时间范围
        self._current_chart_type = 'K线图'  # 图表类型
        self._current_indicators = ['MA', 'MACD']

        # R282: 指标区域归属持久化（{指标名: 'indicator1'|'indicator2'}）
        # 用户通过"指标1/指标2"下拉框切换的区域归属，在 left_panel 指标事件重发时保留
        self._indicator_region_map: Dict[str, str] = {}
        # R282: 用户自定义参数持久化（{指标名: {参数名: 值}}）
        # 对话框改参后回存，后续 left_panel 重选指标（事件不带 indicator_params）时不丢失
        self._indicator_user_params: Dict[str, Dict[str, Any]] = {}

        # 回测区间
        from PyQt5.QtCore import QDate
        self._start_date = QDate.currentDate().addYears(-1)
        self._end_date = QDate.currentDate()

        # 数据加载线程
        self._loader_thread = None

        # 获取统一图表服务
        try:
            self.unified_chart_service = get_unified_chart_service(
                data_source=self.chart_service)
        except ImportError:
            logger.warning("统一图表服务不可用，使用原有图表实现")
            self.unified_chart_service = None

        # 图表数据
        self._chart_data = None

        # 多屏面板
        self._multi_screen_panel = None

        super().__init__(parent, coordinator, **kwargs)

        # R295: 分时图实时刷新定时器（3s 轮询，回调见 _refresh_intraday_realtime）。
        # 切到分时图且数据就绪后启动；切到其他图表类型/换股加载期间停止。
        self._intraday_timer = QTimer(self)
        self._intraday_timer.setInterval(3000)
        self._intraday_timer.timeout.connect(self._refresh_intraday_realtime)
        # 分时实时接口未就绪时回退 _load_chart_data 的节流时间戳（避免轮询风暴）
        self._last_intraday_fallback_ts = 0.0

    def _create_widgets(self) -> None:
        """创建UI组件"""
             # 创建主布局
        main_layout = QVBoxLayout(self._root_frame)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)

        # 创建工具栏 - 移动到图表上方
        toolbar = QToolBar()
        toolbar.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        main_layout.addWidget(toolbar)
        self.add_widget('toolbar', toolbar)

        # 周期选择
        toolbar.addWidget(QLabel("周期:"))
        period_combo = QComboBox()
        from core.plugin_types import Period
        period_combo.addItems(Period.all_periods())
        period_combo.setCurrentText("日线")
        toolbar.addWidget(period_combo)
        self.add_widget('period_combo', period_combo)

        # 时间范围选择
        toolbar.addWidget(QLabel("时间范围:"))
        time_range_combo = QComboBox()
        time_range_combo.addItems([
            "最近7天", "最近30天", "最近90天", "最近180天",
            "最近1年", "最近2年", "最近3年", "最近5年", "全部"
        ])
        time_range_combo.setCurrentText("最近1年")
        toolbar.addWidget(time_range_combo)
        self.add_widget('time_range_combo', time_range_combo)

        # 回测区间选择
        from PyQt5.QtWidgets import QDateEdit
        toolbar.addWidget(QLabel("回测区间:"))
        start_date_edit = QDateEdit()
        start_date_edit.setCalendarPopup(True)
        start_date_edit.setDate(QDate.currentDate().addYears(-1))
        toolbar.addWidget(start_date_edit)
        self.add_widget('start_date_edit', start_date_edit)

        toolbar.addWidget(QLabel("至"))
        end_date_edit = QDateEdit()
        end_date_edit.setCalendarPopup(True)
        end_date_edit.setDate(QDate.currentDate())
        toolbar.addWidget(end_date_edit)
        self.add_widget('end_date_edit', end_date_edit)

        # 图表类型选择
        toolbar.addWidget(QLabel("图表类型:"))
        chart_type_combo = QComboBox()
        chart_type_combo.addItems(["K线图", "分时图", "美国线", "收盘价"])
        chart_type_combo.setCurrentText("K线图")
        toolbar.addWidget(chart_type_combo)
        self.add_widget('chart_type_combo', chart_type_combo)

        toolbar.addSeparator()

        # R283: 指标区动态切换下拉框（R267 双指标区收敛为单指标区，移除 indicator2_combo）
        toolbar.addWidget(QLabel("指标:"))
        indicator1_combo = QComboBox()
        indicator1_combo.setMinimumWidth(90)
        indicator1_combo.addItem('无')
        indicator1_combo.addItems(self._get_all_indicator_names())
        indicator1_combo.setCurrentText('MACD')
        toolbar.addWidget(indicator1_combo)
        self.add_widget('indicator1_combo', indicator1_combo)

        toolbar.addSeparator()

        # 多屏切换按钮
        multi_screen_action = QAction("多屏", self._root_frame)
        multi_screen_action.setStatusTip("切换到多屏模式")
        toolbar.addAction(multi_screen_action)
        self.add_widget('multi_screen_action', multi_screen_action)

        # 创建分裂器
        splitter = QSplitter(Qt.Vertical)
        main_layout.addWidget(splitter)

        # 创建图表画布
        self.chart_canvas = ChartCanvas(self._root_frame, coordinator=self.coordinator)
        self.add_widget('chart_canvas', self.chart_canvas)
        splitter.addWidget(self.chart_canvas)

        # 创建进度条
        progress_bar = QProgressBar()
        progress_bar.setVisible(False)
        progress_bar.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        main_layout.addWidget(progress_bar)
        self.add_widget('progress_bar', progress_bar)

        # 连接图表画布的信号
        self.chart_canvas.loading_state_changed.connect(
            self._on_loading_state_changed)
        self.chart_canvas.loading_error.connect(self._on_chart_error)
        self.chart_canvas.loading_progress.connect(self._on_loading_progress)
        self.chart_canvas.request_stat_dialog.connect(self._show_stat_dialog)

        # 创建状态栏
        status_frame = QFrame()
        status_frame.setFrameStyle(QFrame.StyledPanel)
        main_layout.addWidget(status_frame)
        self.add_widget('status_frame', status_frame)

        status_layout = QHBoxLayout(status_frame)
        status_layout.setContentsMargins(10, 5, 10, 5)

        # 状态标签
        status_label = QLabel("就绪")
        status_label.setStyleSheet("color: #6c757d; font-size: 12px;")
        status_layout.addWidget(status_label)
        self.add_widget('status_label', status_label)

        status_layout.addStretch()

        # 数据时间标签已移至右下角

    def _create_chart_controls(self, parent: QWidget) -> None:
        """创建图表控制栏"""
        pass

    def _bind_events(self) -> None:
        """绑定事件处理"""
        try:
            # 周期选择变化 - 正确地将currentText作为参数传递
            period_combo = self.get_widget('period_combo')
            period_combo.currentTextChanged.connect(self._on_period_changed)

            # 时间范围选择变化 - 正确地将currentText作为参数传递
            time_range_combo = self.get_widget('time_range_combo')
            time_range_combo.currentTextChanged.connect(self._on_time_range_changed)

            # 图表类型选择变化 - 正确地将currentText作为参数传递
            chart_type_combo = self.get_widget('chart_type_combo')
            chart_type_combo.currentTextChanged.connect(self._on_chart_type_changed)

            # R277 修复：回测区间控件绑定日期变更（原为无消费者/无信号绑定的"死控件"，
            # 用户修改的日期不会流向任何地方；现保存为状态供回测入口通过 get_backtest_range 消费）
            start_date_edit = self.get_widget('start_date_edit')
            end_date_edit = self.get_widget('end_date_edit')
            if start_date_edit:
                start_date_edit.dateChanged.connect(self._on_backtest_date_changed)
            if end_date_edit:
                end_date_edit.dateChanged.connect(self._on_backtest_date_changed)

            # 工具栏按钮
            multi_screen_action = self.get_widget('multi_screen_action')
            multi_screen_action.triggered.connect(self._toggle_multi_screen)

            # R283: 指标区下拉框 → 动态切换指标（R267 双指标区收敛为单指标区）
            indicator1_combo = self.get_widget('indicator1_combo')
            if indicator1_combo:
                indicator1_combo.currentTextChanged.connect(self._on_region_indicator_changed)
            # R283: 初始化同步——默认值（MACD）在 _create_widgets 的 setCurrentText 中
            # 已设置，早于此处绑定，currentTextChanged 不会触发 → 指标窗从未渲染
            # （旧版"空指标窗"根因）。绑定后主动触发一次保证 3 轴布局与下拉框一致。
            if indicator1_combo:
                self._on_region_indicator_changed(indicator1_combo.currentText())

            # R283: 指标区"指标 ▼"菜单按钮联动——注入指标名称列表 + 桥接选择信号
            chart_canvas = self.get_widget('chart_canvas')
            chart_widget = getattr(chart_canvas, 'chart_widget', None) if chart_canvas else None
            if chart_widget is not None:
                if hasattr(chart_widget, 'set_region_indicator_names'):
                    chart_widget.set_region_indicator_names(
                        ['无'] + self._get_all_indicator_names())
                if hasattr(chart_widget, 'region_indicator_selected'):
                    chart_widget.region_indicator_selected.connect(
                        self._on_chart_region_indicator_selected)

            # 导入安全连接工具
            from utils.qt_helpers import safe_connect

            # 订阅事件总线事件
            if self.event_bus:
                try:
                    from core.events import StockSelectedEvent, IndicatorChangedEvent
                    self.event_bus.subscribe(
                        StockSelectedEvent, self.on_stock_selected)
                    self.event_bus.subscribe(
                        IndicatorChangedEvent, self.on_indicator_changed)
                    self.event_bus.subscribe(
                        UIDataReadyEvent, self._on_ui_data_ready)
                    self.event_bus.subscribe(
                        ThemeChangedEvent, self.on_theme_changed)
                    logger.info(
                        "已订阅StockSelectedEvent, IndicatorChangedEvent, UIDataReadyEvent, ThemeChangedEvent事件")
                except Exception as e:
                    logger.error(f"订阅事件失败: {e}")

        except Exception as e:
            logger.error(f"绑定事件失败: {e}")
            import traceback
            logger.error(traceback.format_exc())

    def _initialize_data(self) -> None:
        """初始化数据"""
        self._update_status("请先从左侧选择股票")

    def _on_loading_state_changed(self, is_loading: bool, message: str):
        pass

    def _on_chart_error(self, error_message: str):
        pass

    def _on_loading_progress(self, progress: int, message: str):
        pass

    @pyqtSlot(UIDataReadyEvent)
    def _on_ui_data_ready(self, event: UIDataReadyEvent) -> None:
        """处理UI数据就绪事件，更新图表"""
        try:
            # 🔴 性能优化P1.4：降低日志级别，减少I/O开销
            logger.debug(f"=== MiddlePanel收到UIDataReadyEvent事件 ===")
            logger.debug(f"事件源: {event.source}")
            logger.debug(f"股票代码: {event.stock_code}")
            logger.debug(f"股票名称: {event.stock_name}")

            # 确保从event.ui_data获取数据
            data = event.ui_data
            if not data:
                logger.error("事件中未包含ui_data")
                self._update_status("错误：事件数据为空")
                return

            logger.debug(f"ui_data包含的键: {list(data.keys())}")

            self.current_stock_code = event.stock_code
            self.current_stock_name = event.stock_name

            # 从数据中提取K线数据 - 支持多种键名
            kdata = None
            for key in ['kline_data', 'kdata', 'kline']:
                if key in data:
                    kdata = data.get(key)
                    logger.debug(f"从键'{key}'中获取到K线数据，类型: {type(kdata)}")
                    break

            if kdata is None:
                logger.error("在ui_data中未找到K线数据")
                logger.error(f"可用的键: {list(data.keys())}")
                self._update_status("错误：无法解析K线数据")
                return

            # 检查数据是否为空
            import pandas as pd
            if isinstance(kdata, pd.DataFrame):
                if kdata.empty:
                    logger.warning(f"K线数据为空DataFrame，股票代码: {self.current_stock_code}")
                    self._update_status("无可用K线数据")
                    # 仍然尝试更新图表以显示"无数据"消息
                    chart_data = self._prepare_chart_data(data)
                    self.chart_canvas.update_chart(chart_data)
                    # R295: 数据就绪后按图表类型同步分时轮询
                    self._sync_intraday_timer()
                    return
                else:
                    logger.debug(f"K线数据验证通过，DataFrame形状: {kdata.shape}")
            elif isinstance(kdata, list):
                if not kdata:
                    logger.warning(f"K线数据为空列表，股票代码: {self.current_stock_code}")
                    self._update_status("无可用K线数据")
                    chart_data = self._prepare_chart_data(data)
                    self.chart_canvas.update_chart(chart_data)
                    # R295: 数据就绪后按图表类型同步分时轮询
                    self._sync_intraday_timer()
                    return
                else:
                    logger.debug(f"K线数据验证通过，列表长度: {len(kdata)}")
            else:
                logger.debug(f"K线数据类型: {type(kdata)}")

            self.current_kdata = kdata

            # 验证数据量是否与时间范围匹配
            data_count = len(kdata) if hasattr(kdata, '__len__') else 0
            if not self._validate_data_count(kdata, self._current_time_range):
                logger.warning(f"数据量验证失败，时间范围: {self._current_time_range}, 数据条数: {data_count}")
                # 继续处理，但在状态栏显示警告
                self._update_status(f"已加载 {self.current_stock_name} ({data_count} 条数据) - 数据量可能不匹配")
            else:
                self._update_status(f"已加载 {self.current_stock_name} ({data_count} 条数据)")

            # 准备并更新图表
            logger.debug("准备图表数据并更新图表")
            chart_data = self._prepare_chart_data(data)
            logger.debug(f"准备的图表数据键: {list(chart_data.keys())}")

            # 确保chart_canvas存在
            if not hasattr(self, 'chart_canvas') or self.chart_canvas is None:
                logger.error("chart_canvas不存在，无法更新图表")
                self._update_status("错误：图表组件不可用")
                return

            logger.info("调用chart_canvas.update_chart")
            self.chart_canvas.update_chart(chart_data)
            logger.info("=== UIDataReadyEvent处理完成 ===")

            # R295: 数据就绪后按图表类型同步分时轮询（分时图启动，其余停止）
            self._sync_intraday_timer()

        except Exception as e:
            logger.error(f"处理UIDataReadyEvent事件失败: {e}", exc_info=True)
            self._update_status(f"错误: {e}")
            # 尝试显示错误信息给用户
            if hasattr(self, 'chart_canvas') and self.chart_canvas:
                try:
                    self.chart_canvas._show_error_message(f"图表更新失败: {e}")
                except Exception:
                    pass

    def _prepare_chart_data(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """准备传递给图表控件的数据"""
        try:
            # 🔴 性能优化P1.4：降低日志级别，减少I/O开销
            logger.debug("=== 准备图表数据 ===")
            logger.debug(f"输入数据键: {list(data.keys())}")

            # 创建图表数据副本
            chart_data = data.copy()

            # 添加或更新基本信息
            if hasattr(self, 'current_stock_name') and self.current_stock_name:
                chart_data['title'] = self.current_stock_name
                chart_data['stock_name'] = self.current_stock_name
                logger.debug(f"设置股票名称: {self.current_stock_name}")

            if hasattr(self, 'current_stock_code') and self.current_stock_code:
                chart_data['stock_code'] = self.current_stock_code
                logger.debug(f"设置股票代码: {self.current_stock_code}")

            # 确保K线数据存在且格式正确
            kline_data = None
            for key in ['kline_data', 'kdata', 'kline']:
                if key in chart_data:
                    kline_data = chart_data[key]
                    # 统一使用 'kline_data' 键
                    if key != 'kline_data':
                        chart_data['kline_data'] = kline_data
                        logger.debug(f"将键'{key}'统一为'kline_data'")
                    break

            if kline_data is not None:
                logger.debug(f"K线数据类型: {type(kline_data)}")
                if hasattr(kline_data, 'shape'):
                    logger.debug(f"K线数据形状: {kline_data.shape}")
                elif hasattr(kline_data, '__len__'):
                    logger.debug(f"K线数据长度: {len(kline_data)}")
            else:
                logger.warning("准备的图表数据中没有K线数据")

            # 添加其他必要的字段
            if 'period' not in chart_data and hasattr(self, '_current_period'):
                chart_data['period'] = self._current_period

            if 'time_range' not in chart_data and hasattr(self, '_current_time_range'):
                chart_data['time_range'] = self._current_time_range

            if 'chart_type' not in chart_data and hasattr(self, '_current_chart_type'):
                chart_data['chart_type'] = self._current_chart_type

            logger.debug(f"最终图表数据键: {list(chart_data.keys())}")
            logger.debug("=== 图表数据准备完成 ===")

            return chart_data

        except Exception as e:
            logger.error(f"准备图表数据失败: {e}", exc_info=True)
            # 返回原始数据作为回退
            return data

    def _refresh_chart(self) -> None:
        """刷新图表，使用当前数据"""
        try:
            # 触发协调器重新加载数据
            self._update_status("正在刷新数据...")
            self.event_bus.publish(
                StockSelectedEvent(
                    stock_code=self._current_stock_code,
                    stock_name=self._current_stock_name
                )
            )
        except Exception as e:
            logger.error(f"Failed to refresh chart: {e}")
            self._update_status(f"刷新失败: {e}")

    def _load_chart_data(self) -> None:
        """加载图表数据

        根据当前的股票代码、周期、时间范围和图表类型，创建并发布StockSelectedEvent事件。
        如果没有选择股票，则仅保存当前的参数设置，不加载数据。
        """
        try:
            # 确保股票代码存在
            if not self._current_stock_code:
                # 仅保存参数设置，不发出警告
                # logger.warning("无法加载图表数据：股票代码为空")
                return

            # R295: 换股/切周期加载期间停止分时轮询，避免轮询结果覆盖新加载数据
            # （_on_ui_data_ready 数据就绪后按图表类型恢复轮询）
            # __dict__.get 防御：QObject.__getattr__ 在未初始化实例上抛 RuntimeError
            _timer = self.__dict__.get('_intraday_timer')
            if _timer is not None:
                _timer.stop()

            logger.info(f"加载图表数据：{self._current_stock_code}, 周期：{self._current_period}, 时间范围：{self._current_time_range}, 图表类型：{self._current_chart_type}")

            # 创建并发布StockSelectedEvent事件
            event = StockSelectedEvent(
                stock_code=self._current_stock_code,
                stock_name=self._current_stock_name,
                period=self._current_period,
                time_range=self._current_time_range,
                chart_type=self._current_chart_type
            )

            # 发布事件
            self._update_status(f"正在加载 {self._current_stock_name} 数据...")
            self.event_bus.publish(event)

        except Exception as e:
            logger.error(f"加载图表数据失败: {e}", exc_info=True)
            self._update_status(f"加载失败: {e}")

    def _on_stock_selected(self, event: StockSelectedEvent) -> None:
        """处理股票选择事件

        当用户选择了一只股票时，更新当前的股票代码和名称，然后加载图表数据。

        Args:
            event: 股票选择事件
        """
        try:
            if not event or not event.stock_code:
                return

            logger.info(f"[MiddlePanel] 收到事件: period={event.period}, time_range={event.time_range}, chart_type={event.chart_type}")

            # 更新当前股票信息
            self._current_stock_code = event.stock_code
            self._current_stock_name = event.stock_name

            # 如果事件中包含周期、时间范围和图表类型，则更新当前值
            # 否则使用已有的默认值
            if event.period:
                self._current_period = event.period

            if event.time_range:
                self._current_time_range = event.time_range

            if event.chart_type:
                self._current_chart_type = event.chart_type

            logger.info(f"[MiddlePanel] 当前状态: period={self._current_period}, time_range={self._current_time_range}, chart_type={self._current_chart_type}")

            # 更新UI组件显示
            period_combo = self.get_widget('period_combo')
            if period_combo and self._current_period:
                index = period_combo.findText(self._current_period)
                if index >= 0:
                    period_combo.setCurrentIndex(index)

            time_range_combo = self.get_widget('time_range_combo')
            if time_range_combo and self._current_time_range:
                index = time_range_combo.findText(self._current_time_range)
                if index >= 0:
                    time_range_combo.setCurrentIndex(index)

            chart_type_combo = self.get_widget('chart_type_combo')
            if chart_type_combo and self._current_chart_type:
                index = chart_type_combo.findText(self._current_chart_type)
                if index >= 0:
                    chart_type_combo.setCurrentIndex(index)

            logger.info(f"股票选择: {self._current_stock_name} ({self._current_stock_code})")

            # 事件回调中只更新状态，不直接渲染、不重复发布事件。
            # 原实现误引用 MiddlePanel 上不存在的 chart_widget 属性
            # (该属性属于 ChartCanvas)，导致 hasattr 恒为 False，即使事件
            # 携带 K 线数据也落入"触发数据加载"分支，再次 publish 同 key 的
            # StockSelectedEvent，形成"发布-订阅-再发布"回环并被事件总线去重。
            # 正确设计: 数据加载统一由 EventCoordinator 负责(带 kline_data
            # 直接使用，否则自行请求)，最终经 UIDataReadyEvent 驱动渲染一次，
            # 避免双重渲染与重复加载。
            kline_data = getattr(event, 'kline_data', None)
            if kline_data is not None:
                logger.info(f"[MiddlePanel] 事件携带K线数据（{len(kline_data) if hasattr(kline_data, '__len__') else 'N/A'}条），等待协调器统一渲染")
            else:
                logger.debug(f"[MiddlePanel] 事件无K线数据，由协调器统一加载，不再重复发布事件")

        except Exception as e:
            logger.error(f"处理股票选择事件失败: {e}", exc_info=True)

    def _toggle_multi_screen(self) -> None:
        """切换多屏显示"""
        try:
            # 检查是否已经有多屏面板
            if hasattr(self, '_multi_screen_panel') and self._multi_screen_panel:
                # 切换回单屏模式
                self._switch_to_single_screen()
            else:
                # 切换到多屏模式
                self._switch_to_multi_screen()

        except Exception as e:
            logger.error(f"Failed to toggle multi screen: {e}")
            show_user_error(self._root_frame, "错误", e, context='多屏切换失败:', level='critical')

    def _switch_to_multi_screen(self) -> None:
        """切换到多屏模式"""
        try:
            # 隐藏当前单屏图表
            chart_canvas = self.get_widget('chart_canvas')
            chart_canvas.setVisible(False)

            # 创建多屏面板
            from gui.widgets.multi_chart_panel import MultiChartPanel
            from PyQt5.QtWidgets import QVBoxLayout

            # 检查main_chart_frame是否存在，如果不存在则使用chart_canvas的父窗口
            main_chart_frame = self.get_widget('main_chart_frame')
            if main_chart_frame is None:
                # 使用chart_canvas的父窗口作为容器
                main_chart_frame = chart_canvas.parent()
                # 将其添加到widgets中，以便后续可以通过get_widget获取
                self.add_widget('main_chart_frame', main_chart_frame)

            # 确保main_chart_frame有布局
            if main_chart_frame.layout() is None:
                main_chart_layout = QVBoxLayout(main_chart_frame)
                main_chart_layout.setContentsMargins(0, 0, 0, 0)
                main_chart_layout.setSpacing(0)
            else:
                main_chart_layout = main_chart_frame.layout()

            # 创建多屏面板
            self._multi_screen_panel = MultiChartPanel(main_chart_frame)
            main_chart_layout.addWidget(self._multi_screen_panel)

            # 设置数据管理器
            from core.services.unified_data_manager import get_unified_data_manager
            data_manager = get_unified_data_manager()
            if data_manager:
                logger.info("为多屏面板设置数据管理器")
                self._multi_screen_panel.set_data_manager(data_manager)
            else:
                logger.error("无法获取数据管理器")

            # 设置股票列表
            if hasattr(self.coordinator, 'get_stock_list'):
                stock_list = self.coordinator.get_stock_list()
                if stock_list:
                    logger.info(f"为多屏面板设置股票列表，共 {len(stock_list)} 只股票")
                    self._multi_screen_panel.set_stock_list(stock_list)

            # 更新按钮文本
            multi_screen_action = self.get_widget('multi_screen_action')
            multi_screen_action.setText("单屏")
            multi_screen_action.setStatusTip("切换到单屏模式")

            # 如果有当前股票数据，在多屏中显示
            if self._chart_data and self._current_stock_code:
                self._multi_screen_panel.load_stock_data(
                    self._current_stock_code,
                    self._current_stock_name,
                    self._chart_data
                )

            self._update_status("已切换到多屏模式")

            # 发布多屏模式切换事件
            self.event_bus.publish(MultiScreenToggleEvent(is_multi_screen=True))

        except Exception as e:
            logger.error(f"Failed to switch to multi screen: {e}")
            raise

    def _switch_to_single_screen(self) -> None:
        """切换到单屏模式"""
        try:
            # 移除多屏面板
            if hasattr(self, '_multi_screen_panel') and self._multi_screen_panel:
                self._multi_screen_panel.setParent(None)
                self._multi_screen_panel.deleteLater()
                self._multi_screen_panel = None

            # 显示单屏图表
            chart_canvas = self.get_widget('chart_canvas')
            chart_canvas.setVisible(True)

            # 更新按钮文本
            multi_screen_action = self.get_widget('multi_screen_action')
            multi_screen_action.setText("多屏")
            multi_screen_action.setStatusTip("切换到多屏模式")

            self._update_status("已切换到单屏模式")

            # 发布多屏模式切换事件
            self.event_bus.publish(MultiScreenToggleEvent(is_multi_screen=False))

        except Exception as e:
            logger.error(f"Failed to switch to single screen: {e}")
            raise

    def _update_status(self, message: str) -> None:
        """更新状态"""
        status_label = self.get_widget('status_label')
        status_label.setText(message)

    def _on_period_changed(self, period) -> None:
        """处理周期变更事件"""
        try:
            logger.info(f"周期变更: {period}")
            self._current_period = period

            # 加载图表数据
            self._load_chart_data()

        except Exception as e:
            logger.error(f"处理周期变更失败: {e}", exc_info=True)

    def _on_time_range_changed(self, time_range) -> None:
        """处理时间范围变更事件"""
        try:
            logger.info(f"时间范围变更: {time_range}")
            self._current_time_range = time_range

            # 自动更新回测区间
            start_date, end_date = self._parse_time_range_to_dates(time_range)

            # 更新回测区间控件
            start_date_edit = self.get_widget('start_date_edit')
            end_date_edit = self.get_widget('end_date_edit')

            if start_date_edit:
                start_date_edit.setDate(start_date)
            if end_date_edit:
                end_date_edit.setDate(end_date)

            logger.info(f"回测区间已自动更新: {start_date.toString('yyyy-MM-dd')} 至 {end_date.toString('yyyy-MM-dd')}")

            # 验证周期和时间范围的兼容性
            if not self._validate_period_time_range_compatibility(self._current_period, time_range):
                self._update_status(f"警告：{self._current_period} 与 {time_range} 可能不兼容")

            # 加载图表数据
            self._load_chart_data()

        except Exception as e:
            logger.error(f"处理时间范围变更失败: {e}", exc_info=True)

    def _on_backtest_date_changed(self, date) -> None:
        """R277: 回测区间日期变更处理，保存状态供回测入口消费

        原实现中 start_date_edit/end_date_edit 无任何信号绑定与读取方，
        用户手动修改的回测区间不流向任何业务逻辑（死控件）。
        """
        try:
            start_date_edit = self.get_widget('start_date_edit')
            end_date_edit = self.get_widget('end_date_edit')
            if start_date_edit:
                self._start_date = start_date_edit.date()
            if end_date_edit:
                self._end_date = end_date_edit.date()
            logger.debug(f"回测区间更新: {self._start_date.toString('yyyy-MM-dd')} "
                         f"至 {self._end_date.toString('yyyy-MM-dd')}")
        except Exception as e:
            logger.error(f"更新回测区间状态失败: {e}", exc_info=True)

    def get_backtest_range(self) -> tuple:
        """R277: 获取当前回测区间，供回测入口（main_window_coordinator）消费

        Returns:
            tuple: (start_str, end_str)，格式 yyyy-MM-dd；未初始化时返回 (None, None)
        """
        try:
            if hasattr(self, '_start_date') and hasattr(self, '_end_date'):
                return (self._start_date.toString('yyyy-MM-dd'),
                        self._end_date.toString('yyyy-MM-dd'))
            return (None, None)
        except Exception as e:
            logger.warning(f"获取回测区间失败: {e}")
            return (None, None)

    def _parse_time_range_to_dates(self, time_range: str) -> tuple:
        """将时间范围文本解析为开始和结束日期

        Args:
            time_range: 时间范围文本，如"最近7天"、"最近1年"等

        Returns:
            tuple: (开始日期, 结束日期) 的QDate对象
        """

        end_date = QDate.currentDate()  # 结束日期总是当前日期

        # 时间范围映射（天数）
        time_range_map = {
            "最近7天": 7,
            "最近30天": 30,
            "最近90天": 90,
            "最近180天": 180,
            "最近1年": 365,
            "最近2年": 365 * 2,
            "最近3年": 365 * 3,
            "最近5年": 365 * 5,
            "全部": 365 * 10  # 对于"全部"，我们假设为10年
        }

        days = time_range_map.get(time_range, 365)  # 默认1年
        start_date = end_date.addDays(-days)

        return start_date, end_date

    def _validate_period_time_range_compatibility(self, period: str, time_range: str) -> bool:
        """验证周期和时间范围的兼容性

        Args:
            period: 周期，如"日线"、"5分钟"等
            time_range: 时间范围，如"最近7天"、"最近1年"等

        Returns:
            bool: 是否兼容
        """
        try:
            from core.plugin_types import Period

            # 对于分钟级别的数据，时间范围不应该太长
            if Period.is_intraday(period):
                long_ranges = ['最近2年', '最近3年', '最近5年', '全部']
                if time_range in long_ranges:
                    logger.warning(f"分钟级数据 {period} 与长时间范围 {time_range} 可能不兼容，数据量会很大")
                    return False

            # 对于短时间范围，周线和月线可能数据点太少
            normalized_period = Period.normalize(period)
            if normalized_period in [Period.WEEK.value, Period.MONTH.value]:
                short_ranges = ['最近7天', '最近30天']
                if time_range in short_ranges:
                    logger.warning(f"长周期数据 {period} 与短时间范围 {time_range} 可能不兼容，数据点太少")
                    return False

            return True

        except Exception as e:
            logger.error(f"验证周期和时间范围兼容性失败: {e}")
            return False  # 校验异常fail-closed,不假设兼容

    def _validate_data_count(self, data, time_range: str) -> bool:
        """验证数据量是否与时间范围匹配

        Args:
            data: 数据（DataFrame或list）
            time_range: 时间范围文本

        Returns:
            bool: 数据量是否合理
        """
        try:
            # 修复DataFrame验证问题
            if data is None:
                logger.warning("数据为None")
                return False

            # 对于DataFrame，使用.empty检查
            if hasattr(data, 'empty') and data.empty:
                logger.warning("数据为空DataFrame")
                return False

            # 对于list或其他可迭代对象，使用len检查
            if hasattr(data, '__len__') and len(data) == 0:
                logger.warning("数据长度为0")
                return False

            # 获取数据长度
            data_length = len(data) if hasattr(data, '__len__') else 0
            if data_length == 0:
                logger.warning("数据长度为0")
                return False

            # 时间范围映射（预期交易日数量）
            time_range_map = {
                "最近7天": (3, 7),      # 最少3天，最多7天
                "最近30天": (15, 25),   # 最少15天，最多25天
                "最近90天": (45, 70),   # 最少45天，最多70天
                "最近180天": (90, 140),  # 最少90天，最多140天
                "最近1年": (200, 300),  # 最少200天，最多300天
                "最近2年": (400, 600),  # 最少400天，最多600天
                "最近3年": (600, 900),  # 最少600天，最多900天
                "最近5年": (1000, 1500),  # 最少1000天，最多1500天
            }

            if time_range in time_range_map:
                min_expected, max_expected = time_range_map[time_range]

                if data_length < min_expected:
                    logger.warning(f"数据量可能不足：{time_range} 期望至少{min_expected}条数据，实际获得{data_length}条")
                    return False
                elif data_length > max_expected * 2:  # 如果数据量过多也提醒
                    logger.warning(f"数据量可能过多：{time_range} 期望最多{max_expected}条数据，实际获得{data_length}条")
                    # 不返回False，因为数据多不是错误
                else:
                    logger.info(f"数据量正常：{time_range} 获得{data_length}条数据，在预期范围内")

            return True

        except Exception as e:
            logger.error(f"验证数据量失败: {e}")
            return False  # 校验异常fail-closed,不假设正常

    def _on_chart_type_changed(self, chart_type) -> None:
        """处理图表类型变更事件"""
        try:
            logger.info(f"图表类型变更: {chart_type}")
            self._current_chart_type = chart_type

            # R295: 分时图启动实时轮询定时器，其他图表类型停止
            self._sync_intraday_timer()

            # R293-G2: 分时图强制 1min 周期——分时图数据源必须为当日 1min K线，
            # 若停留在日线等非分钟周期，分时分支无当日分钟数据无法成线。
            # 联动当前周期为'分时'(1min) 并同步周期下拉框（屏蔽信号，避免
            # _on_period_changed 二次触发 _load_chart_data 造成重复加载）。
            if chart_type == '分时图':
                from core.plugin_types import Period
                self._current_period = Period.get_display_name(Period.MIN1.value)  # '分时'
                period_combo = self.get_widget('period_combo')
                if period_combo:
                    index = period_combo.findText(self._current_period)
                    if index >= 0:
                        blocked = period_combo.blockSignals(True)
                        try:
                            period_combo.setCurrentIndex(index)
                        finally:
                            period_combo.blockSignals(blocked)

            # 加载图表数据
            self._load_chart_data()

        except Exception as e:
            logger.error(f"处理图表类型变更失败: {e}", exc_info=True)

    def _sync_intraday_timer(self) -> None:
        """R295: 按当前图表类型同步分时轮询定时器（分时图启动，其余停止）

        防御性读取用 self.__dict__.get（QObject.__getattr__ 在未初始化实例上
        抛 RuntimeError 而非 AttributeError，getattr 默认值不生效；__dict__
        是纯 Python 层，object.__new__ 构造的旧实例/测试 stub 安全返回 None）。
        """
        timer = self.__dict__.get('_intraday_timer')
        if timer is None:
            return
        if self.__dict__.get('_current_chart_type') == '分时图':
            if not timer.isActive():
                timer.start()
        else:
            timer.stop()

    @staticmethod
    def _convert_intraday_to_kline(intraday_df) -> Optional[pd.DataFrame]:
        """R295: 分时数据 → 类1min K线 DataFrame（零渲染层改动复用分时渲染分支）

        Args:
            intraday_df: 分时数据（index=DatetimeIndex，列 [price, vol, amount]，
                兼容含 datetime 列的变体）

        Returns:
            列 [datetime, open, high, low, close, volume] 的 DataFrame；
            输入 attrs 含 prev_close（R295-VWAP V-02 昨收精确化，腾讯分时
            qt[4] 昨收透传）时附加 prev_close 列（每行同值 float），无 attrs
            时输出保持原列（渲染侧回退历史 close 近似）；
            空/无法定位时刻时返回 None
        """
        try:
            if intraday_df is None or len(intraday_df) == 0:
                return None
            df = intraday_df.copy()
            if 'datetime' not in df.columns:
                if isinstance(df.index, pd.DatetimeIndex):
                    df['datetime'] = df.index
                else:
                    return None  # 无法定位时刻，拒绝转换
            price = pd.to_numeric(df['price'], errors='coerce')
            vol_col = 'vol' if 'vol' in df.columns else 'volume'
            vol = (pd.to_numeric(df[vol_col], errors='coerce').fillna(0)
                   if vol_col in df.columns else pd.Series(0.0, index=df.index))
            out = pd.DataFrame({
                'datetime': pd.to_datetime(df['datetime']),
                'open': price, 'high': price, 'low': price, 'close': price,
                'volume': vol,
            })
            # R295-VWAP V-02: 昨收精确化 —— 从输入 attrs 透传 prev_close 列
            # (每行同值 float, 渲染侧分时昨收参考线优先读此列; 无 attrs 保持原列)
            prev_close = intraday_df.attrs.get('prev_close')
            if prev_close is not None:
                out['prev_close'] = float(prev_close)
            return out.dropna(subset=['close'])
        except Exception as e:
            logger.debug(f"分时数据转类K线失败: {e}")
            return None

    def _refresh_intraday_realtime(self) -> None:
        """R295: 分时图实时刷新（QTimer 3s 轮询回调）

        优先 unified_data_manager.get_intraday_data(symbol)（实时分时 240 点）；
        接口未就绪时节流回退 _load_chart_data（1min K线聚合路径）；接口返回空/
        异常时静默跳过（保持上次渲染）。任何异常都不得冒泡到 Qt 事件循环。
        防御性读取统一用 self.__dict__.get（QObject.__getattr__ 在未初始化
        实例上抛 RuntimeError 而非 AttributeError）。
        """
        try:
            if self.__dict__.get('_current_chart_type') != '分时图':
                return
            if not self.__dict__.get('_current_stock_code'):
                return
            # 防抖：数据加载进行中不覆盖（ChartCanvas.is_loading 由骨架屏维护）
            canvas = self.__dict__.get('chart_canvas')
            if canvas is not None and getattr(canvas, 'is_loading', False):
                return

            intraday_df = None
            fallback = False
            try:
                from core.services.unified_data_manager import get_unified_data_manager
                data_manager = get_unified_data_manager()
                if data_manager is not None and hasattr(data_manager, 'get_intraday_data'):
                    intraday_df = data_manager.get_intraday_data(self._current_stock_code)
                else:
                    fallback = True  # 实时分时接口未就绪 → 回退 1min K线聚合
            except Exception as e:
                logger.debug(f"分时实时数据获取失败，跳过本次刷新: {e}")

            if fallback:
                # 节流：30s 内最多回退一次，避免接口缺失时轮询风暴
                now = time.time()
                if now - self.__dict__.get('_last_intraday_fallback_ts', 0.0) > 30.0:
                    self._last_intraday_fallback_ts = now
                    self._load_chart_data()
                return

            if intraday_df is None or len(intraday_df) == 0:
                logger.debug(f"分时实时数据为空（{self._current_stock_code}），保持上次渲染")
                return

            kline_df = self._convert_intraday_to_kline(intraday_df)
            if kline_df is None or kline_df.empty:
                return

            chart_data = {
                'kline_data': kline_df,
                'stock_code': self._current_stock_code,
                'title': self.__dict__.get('_current_stock_name', ''),
                'chart_type': '分时图',
                'period': '分时',
            }
            self.chart_canvas.update_chart(chart_data)
        except Exception as e:
            logger.debug(f"分时图实时刷新失败: {e}")

    def _get_all_indicator_names(self) -> list:
        """获取全量指标列表（内置 + TA-Lib 动态枚举 + DB 指标表全量，按 name 去重内置优先）

        R282: 数据源由「内置 + TA-Lib」扩展为「内置 + TA-Lib + DB indicator 表」，
        保证 DB 中新增/自定义指标自动出现在下拉框（去重同名）。

        Returns:
            List[str]: 指标名称列表（不含 '无'）
        """
        try:
            from core.indicators.indicators_algorithm import get_talib_real_indicator_list
            talib_list = get_talib_real_indicator_list()
        except Exception as e:
            logger.warning(f"TA-Lib 指标列表获取失败，使用兜底列表: {e}")
            talib_list = ['SMA', 'EMA', 'MACD', 'RSI', 'STOCH', 'BBANDS',
                          'CCI', 'ADX', 'WILLR', 'MOM', 'ROC']
        db_names = []
        try:
            from core.indicator_adapter import get_all_indicators_metadata
            all_metadata = get_all_indicators_metadata()
            if isinstance(all_metadata, list):
                db_names = [m.get('name') for m in all_metadata if m.get('name')]
            elif isinstance(all_metadata, dict):
                db_names = list(all_metadata.keys())
        except Exception as e:
            logger.debug(f"DB 指标列表获取失败（不影响 TA-Lib 列表）: {e}")
        seen = set()
        names = []
        for n in list(self._BUILTIN_LIST) + list(talib_list) + db_names:
            if n and n not in seen:
                seen.add(n)
                names.append(n)
        return names

    @pyqtSlot(str)
    def _on_region_indicator_changed(self, text: str) -> None:
        """R283: 指标区下拉框切换 → 重组指标列表并更新图表（R267 双区域收敛为单指标区）

        指标下拉框(indicator1_combo) → region='indicator1' → indicator_ax
        选择"无"则清空指标区。
        """
        try:
            indicator1_combo = self.get_widget('indicator1_combo')
            if not indicator1_combo:
                return

            chart_canvas = self.get_widget('chart_canvas')
            if not chart_canvas:
                return
            chart_widget = getattr(chart_canvas, 'chart_widget', None) or chart_canvas
            if not chart_widget:
                return

            region = 'indicator1'
            name = indicator1_combo.currentText()
            indicator_list = []
            if not name or name == '无':
                # R282: 清空区域 → 移除该区域的历史归属，避免重选时误回填
                self._indicator_region_map = {
                    k: v for k, v in self._indicator_region_map.items() if v != region}
            else:
                # R282: 记录指标 → 区域归属（供 left_panel 指标事件重发时保留区域）
                self._indicator_region_map[name] = region
                group = 'builtin' if name in self._BUILTIN_INDICATORS else 'talib'
                params = dict(self._TALIB_DEFAULT_PARAMS.get(name, {})) if group == 'talib' else {}
                # R282: 合并用户在对话框设置的自定义参数（region 下拉框场景同样生效）
                user_params = self._indicator_user_params.get(name, {}) or {}
                if user_params:
                    params = {**params, **user_params}
                indicator_list.append({
                    "name": name,
                    "params": params,
                    "group": group,
                    "region": region,
                })

            if hasattr(chart_widget, 'on_indicator_selected'):
                chart_widget.on_indicator_selected(indicator_list)
                logger.info(
                    f"指标区下拉框切换: {[(ind['name'], ind['region']) for ind in indicator_list]}")
        except Exception as e:
            logger.error(f"指标区切换失败: {e}")
            import traceback
            logger.error(traceback.format_exc())

    def _on_chart_region_indicator_selected(self, region: str, names) -> None:
        """R283+: 指标区"指标 ▼"菜单选择 → 复用下拉框渲染链路（收敛为单指标区）

        兼容字符串（旧调用）与列表（菜单多选）：
        - 空列表 → 清空指标区
        - 单选 → 走 indicator1_combo 既有链路（值变化时 currentTextChanged 自动
          渲染；相同值时手动补触发，避免重复渲染）
        - 多选 → 直接重组多指标列表调 on_indicator_selected，并同步下拉框显示
          （blockSignals 避免 setCurrentText 触发二次渲染）
        """
        try:
            if isinstance(names, str):
                names = [names]
            names = list(names or [])

            if len(names) == 1:
                # 单选 → 复用下拉框链路
                combo = self.get_widget('indicator1_combo')
                if not combo:
                    return
                old = combo.currentText()
                combo.setCurrentText(names[0])
                if old == names[0]:
                    self._on_region_indicator_changed(names[0])
                return

            # 多选/清空 → 直接重组指标列表渲染
            chart_canvas = self.get_widget('chart_canvas')
            if not chart_canvas:
                return
            chart_widget = getattr(chart_canvas, 'chart_widget', None) or chart_canvas
            if not chart_widget:
                return

            indicator_list = []
            if names:
                for name in names:
                    # R282: 记录指标 → 区域归属（供 left_panel 指标事件重发时保留区域）
                    self._indicator_region_map[name] = region
                    group = 'builtin' if name in self._BUILTIN_INDICATORS else 'talib'
                    params = dict(self._TALIB_DEFAULT_PARAMS.get(name, {})) if group == 'talib' else {}
                    # R282: 合并用户在对话框设置的自定义参数（菜单场景同样生效）
                    user_params = self._indicator_user_params.get(name, {}) or {}
                    if user_params:
                        params = {**params, **user_params}
                    indicator_list.append({
                        "name": name,
                        "params": params,
                        "group": group,
                        "region": region,
                    })
            else:
                self._indicator_region_map = {
                    k: v for k, v in self._indicator_region_map.items() if v != region}

            if hasattr(chart_widget, 'on_indicator_selected'):
                chart_widget.on_indicator_selected(indicator_list)
                logger.info(
                    f"指标菜单多选: {[ind['name'] for ind in indicator_list]}")

            # 同步下拉框显示（blockSignals 避免 setCurrentText 触发二次渲染）
            combo = self.get_widget('indicator1_combo')
            if combo is not None and hasattr(combo, 'blockSignals'):
                old_block = combo.blockSignals(True)
                try:
                    combo.setCurrentText(names[0] if names else '无')
                finally:
                    combo.blockSignals(old_block)
        except Exception as e:
            logger.error(f"处理图表指标菜单选择失败: {e}")
            import traceback
            logger.error(traceback.format_exc())

    @pyqtSlot(object)
    def on_indicator_changed(self, event: IndicatorChangedEvent) -> None:
        """响应指标变化事件"""
        try:
            # 从事件中提取指标列表
            selected_indicators = event.selected_indicators if hasattr(event, 'selected_indicators') else event.data.get('selected_indicators', [])
            logger.info(f"MiddlePanel收到指标变更事件: {selected_indicators}")

            # 获取chart_widget（注意：self.chart_canvas是ChartCanvas容器，其内部有真正的chart_widget）
            chart_canvas = self.get_widget('chart_canvas')
            if not chart_canvas:
                logger.warning("无法获取chart_canvas，跳过指标更新")
                return

            # 从ChartCanvas中获取真正的chart_widget
            if hasattr(chart_canvas, 'chart_widget'):
                chart_widget = chart_canvas.chart_widget
                logger.info(f"从ChartCanvas中获取到实际的chart_widget")
            else:
                # 如果ChartCanvas没有chart_widget属性，尝试直接使用chart_canvas
                logger.warning("ChartCanvas没有chart_widget属性，尝试直接使用chart_canvas")
                chart_widget = chart_canvas

            if not chart_widget:
                logger.warning("无法获取有效的chart_widget，跳过指标更新")
                return

            # 定义内置指标列表（这些指标在indicator_mixin中有专门处理）R267: 复用类常量
            builtin_indicators = self._BUILTIN_INDICATORS

            # 定义talib指标的默认参数 R267: 复用类常量
            talib_default_params = self._TALIB_DEFAULT_PARAMS

            # 将指标名称转换为完整格式，并根据名称智能判断group
            indicator_list = []
            for ind_name in selected_indicators:
                # 如果已经是字典格式，直接使用
                if isinstance(ind_name, dict):
                    indicator_list.append(ind_name)
                else:
                    # 否则转换为标准格式
                    # 根据指标名称判断group：builtin或talib
                    group = 'builtin' if ind_name in builtin_indicators else 'talib'
                    # 为talib指标提供默认参数
                    params = talib_default_params.get(ind_name, {}) if group == 'talib' else {}
                    # R245: 合并用户参数（indicator_params 结构 {指标名: {参数名: 值}}，来自 IndicatorParamsDialog）
                    event_params = getattr(event, 'indicator_params', {}) or {}
                    user_params = event_params.get(ind_name, {}) if isinstance(event_params, dict) else {}
                    if user_params:
                        params = {**params, **user_params}
                        # R282: 对话框改参回存 → 后续 left_panel 重选指标（事件不带参数）不丢失
                        self._indicator_user_params[ind_name] = dict(user_params)
                    else:
                        # R282: 事件未带新参数 → 复用历史用户参数（改参持久化）
                        saved_params = self._indicator_user_params.get(ind_name, {}) or {}
                        if saved_params:
                            params = {**params, **saved_params}
                    # R282: 保留用户通过"指标1/指标2"下拉框设定的区域归属（默认 indicator1）
                    region = self._indicator_region_map.get(ind_name, 'indicator1')
                    indicator_list.append({
                        "name": ind_name,
                        "params": params,
                        "group": group,
                        "region": region,
                    })

            logger.info(f"转换后的指标列表: {[ind['name'] for ind in indicator_list]}")
            logger.info(f"指标分组信息: {[(ind['name'], ind['group']) for ind in indicator_list]}")

            # 更新chart_widget的active_indicators
            if hasattr(chart_widget, 'on_indicator_selected'):
                chart_widget.on_indicator_selected(indicator_list)
                logger.info(f"已通过on_indicator_selected更新主图指标")
            elif hasattr(chart_widget, 'active_indicators'):
                chart_widget.active_indicators = indicator_list
                # 如果有current_kdata，触发图表更新
                if hasattr(chart_widget, 'current_kdata') and chart_widget.current_kdata is not None:
                    chart_widget.update_chart({
                        'kdata': chart_widget.current_kdata,
                        'indicators_data': {}  # 传递空的indicators_data，因为builtin指标会自己计算
                    })
                    logger.info(f"已直接设置active_indicators并更新主图")
            else:
                logger.warning("chart_widget没有on_indicator_selected或active_indicators属性")

        except Exception as e:
            logger.error(f"处理指标变更事件失败: {e}")
            import traceback
            logger.error(traceback.format_exc())

    def on_stock_selected(self, event: StockSelectedEvent) -> None:
        """处理股票选择事件"""
        # 调用内部方法处理股票选择事件
        self._on_stock_selected(event)

    def on_theme_changed(self, event: ThemeChangedEvent) -> None:
        """处理主题变化事件"""
        try:
            if hasattr(event, 'theme_config') and event.theme_config:
                self.apply_theme(event.theme_config)
                logger.info(f"MiddlePanel主题已更新: {event.theme_name}")
            elif hasattr(event, 'theme'):
                self.apply_theme(event.theme)
        except Exception as e:
            logger.error(f"MiddlePanel主题更新失败: {e}")

    def _apply_theme_to_widgets(self, theme: Dict[str, Any]) -> None:
        """应用主题到组件
        
        支持两种数据结构：
        1. 嵌套结构: {'colors': {'background': '...', 'foreground': '...'}}
        2. 扁平结构: {'background': '...', 'foreground': '...'}
        """
        try:
            colors = theme.get('colors', theme)
            
            if not colors or not isinstance(colors, dict):
                colors = theme
            
            bg_color = colors.get('chart_panel_bg', colors.get('background', '#ffffff'))
            fg_color = colors.get('chart_text', colors.get('foreground', '#000000'))
            
            if isinstance(bg_color, str) and bg_color.startswith('rgba(') and bg_color.endswith(')'):
                try:
                    rgba_content = bg_color[5:-1]
                    parts = [p.strip() for p in rgba_content.split(',')]
                    if len(parts) >= 4:
                        r, g, b, a = int(parts[0]), int(parts[1]), int(parts[2]), float(parts[3])
                        bg_color = f'rgba({r},{g},{b},{a})'
                except (ValueError, IndexError):
                    pass
            elif isinstance(bg_color, tuple) and len(bg_color) >= 4:
                r, g, b, a = bg_color[:4]
                bg_color = f'rgba({int(r)},{int(g)},{int(b)},{a})'
            
            if isinstance(fg_color, str) and fg_color.startswith('rgba(') and fg_color.endswith(')'):
                try:
                    rgba_content = fg_color[5:-1]
                    parts = [p.strip() for p in rgba_content.split(',')]
                    if len(parts) >= 4:
                        r, g, b, a = int(parts[0]), int(parts[1]), int(parts[2]), float(parts[3])
                        fg_color = f'rgba({r},{g},{b},{a})'
                except (ValueError, IndexError):
                    pass
            elif isinstance(fg_color, tuple) and len(fg_color) >= 4:
                r, g, b, a = fg_color[:4]
                fg_color = f'rgba({int(r)},{int(g)},{int(b)},{a})'

            if self._root_frame:
                self._root_frame.setStyleSheet(f"""
                    QFrame {{
                        background-color: {bg_color};
                        color: {fg_color};
                    }}
                """)
            
            self._apply_theme_to_chart_widget(colors)
            
            logger.debug(f"MiddlePanel主题已应用到组件: bg={bg_color}, fg={fg_color}")
            
        except Exception as e:
            logger.error(f"应用主题到组件失败: {e}")

    def _apply_theme_to_chart_widget(self, colors: Dict[str, Any]) -> None:
        """应用主题到图表控件"""
        try:
            chart_canvas = self.get_widget('chart_canvas')
            if chart_canvas and hasattr(chart_canvas, 'apply_theme'):
                try:
                    chart_canvas.apply_theme()
                except Exception as e:
                    logger.warning(f"ChartCanvas主题应用失败: {e}")
            
            if hasattr(self, 'chart_widget') and self.chart_widget:
                chart_widget = self.chart_widget
                if hasattr(chart_widget, 'apply_theme'):
                    try:
                        chart_widget.apply_theme()
                    except Exception as e:
                        logger.warning(f"ChartWidget主题应用失败: {e}")
                    
        except Exception as e:
            logger.warning(f"应用主题到图表控件失败: {e}")

    def _on_theme_changed(self, theme) -> None:
        """处理来自 MainWindowCoordinator 的主题变化通知"""
        try:
            if hasattr(self, '_theme_manager') and self._theme_manager:
                theme_config = self._theme_manager.get_theme_colors()
                self.apply_theme(theme_config)
                logger.info("MiddlePanel主题已更新(来自Coordinator)")
            elif hasattr(theme, 'name'):
                from utils.theme import get_theme_manager
                theme_manager = get_theme_manager()
                if theme_manager:
                    theme_config = theme_manager.get_theme_colors(theme)
                    self.apply_theme(theme_config)
                    logger.info("MiddlePanel主题已更新(来自Coordinator-Theme)")
        except Exception as e:
            logger.error(f"MiddlePanel主题更新失败: {e}")

    def get_current_stock(self) -> str:
        """获取当前股票代码"""
        return self._current_stock_code

    def get_current_period(self) -> str:
        """获取当前周期"""
        return self._current_period

    def get_chart_data(self) -> Optional[Dict[str, Any]]:
        """获取图表数据"""
        return __import__('copy').deepcopy(self._chart_data)

    def _show_stat_dialog(self, interval):
        """显示区间统计对话框"""
        try:
            start_idx, end_idx = interval
            chart_canvas = self.get_widget('chart_canvas')
            kdata = getattr(chart_canvas, 'current_kdata', None)

            if kdata is None or (hasattr(kdata, 'empty') and kdata.empty) or (hasattr(kdata, '__len__') and len(kdata) == 0) or start_idx >= end_idx:
                from PyQt5.QtWidgets import QMessageBox
                QMessageBox.warning(self._root_frame, "提示", "区间数据无效！")
                return

            # 获取子区间数据
            sub = kdata.iloc[start_idx:end_idx+1]
            if sub.empty:
                QMessageBox.warning(self._root_frame, "提示", "区间数据无效！")
                return

            # 计算统计指标（完全按照原版逻辑）
            open_ = sub.iloc[0]['open']
            close_ = sub.iloc[-1]['close']
            high = sub['high'].max()
            low = sub['low'].min()
            mean = sub['close'].mean()
            ret = (close_ - open_) / open_ * 100
            max_drawdown = (
                (sub['close'].cummax() - sub['close']) / sub['close'].cummax()).max() * 100
            up_days = (sub['close'] > sub['open']).sum()
            down_days = (sub['close'] < sub['open']).sum()
            amplitude = ((sub['high'] - sub['low']) / sub['close'] * 100)
            amp_mean = amplitude.mean()
            amp_max = amplitude.max()
            vol_mean = sub['volume'].mean()
            vol_sum = sub['volume'].sum()
            returns = sub['close'].pct_change().dropna()
            volatility = returns.std() * (252 ** 0.5) * 100 if not returns.empty else 0
            std_ret = returns.std() * 100 if not returns.empty else 0
            max_up = returns.max() * 100 if not returns.empty else 0
            max_down = returns.min() * 100 if not returns.empty else 0

            # 连续涨跌计算
            up_seq = (sub['close'] > sub['open']).astype(int)
            down_seq = (sub['close'] < sub['open']).astype(int)

            def max_consecutive(arr):
                max_len = cnt = 0
                for v in arr:
                    if v:
                        cnt += 1
                        max_len = max(max_len, cnt)
                    else:
                        cnt = 0
                return max_len

            max_up_seq = max_consecutive(up_seq)
            max_down_seq = max_consecutive(down_seq)
            total_days = len(sub)
            up_ratio = up_days / total_days * 100 if total_days else 0
            down_ratio = down_days / total_days * 100 if total_days else 0
            open_up = (sub['open'] > sub['open'].shift(1)).sum()
            open_down = (sub['open'] < sub['open'].shift(1)).sum()
            close_new_high = (sub['close'] == sub['close'].cummax()).sum()
            close_new_low = (sub['close'] == sub['close'].cummin()).sum()
            gap = (sub['open'] - sub['close'].shift(1)).abs()
            max_gap = gap[1:].max() if len(gap) > 1 else 0
            max_amplitude = amplitude.max()
            max_vol = sub['volume'].max()
            min_vol = sub['volume'].min()

            # 构建统计数据
            stat = {
                '开盘价': open_,
                '收盘价': close_,
                '最高价': high,
                '最低价': low,
                '均价': mean,
                '涨跌幅(%)': ret,
                '最大回撤(%)': max_drawdown,
                '振幅均值(%)': amp_mean,
                '振幅最大(%)': amp_max,
                '区间波动率(年化%)': volatility,
                '区间收益率标准差(%)': std_ret,
                '最大单日涨幅(%)': max_up,
                '最大单日跌幅(%)': max_down,
                '最大单日振幅(%)': max_amplitude,
                '最大跳空缺口': max_gap,
                '成交量均值': vol_mean,
                '成交量总和': vol_sum,
                '最大成交量': max_vol,
                '最小成交量': min_vol,
                '阳线天数': up_days,
                '阴线天数': down_days,
                '阳线比例(%)': up_ratio,
                '阴线比例(%)': down_ratio,
                '最大连续阳线': max_up_seq,
                '最大连续阴线': max_down_seq,
                '开盘上涨次数': open_up,
                '开盘下跌次数': open_down,
                '收盘创新高次数': close_new_high,
                '收盘新低次数': close_new_low
            }

            # 区间统计设置阈值判定（此前设置无人读）
            try:
                from gui.dialogs.interval_stat_settings_dialog import load_settings
                _cfg = load_settings()
                if ret >= _cfg.get('strong_bull', 15):
                    stat['趋势判定'] = f"强多头（涨幅≥{_cfg.get('strong_bull', 15)}%）"
                elif ret <= _cfg.get('strong_bear', -15):
                    stat['趋势判定'] = f"强空头（跌幅≤{_cfg.get('strong_bear', -15)}%）"
                else:
                    stat['趋势判定'] = "震荡区间"
                if std_ret >= _cfg.get('extreme_volatility', 9):  # 日收益标准差(%)达阈值
                    stat['波动判定'] = "极端波动"
                # score_weights 接线: 加权评分 (因子归一口径明示, 权重归一)
                _w = _cfg.get('score_weights') or {}
                _sharpe = (returns.mean() / returns.std() * (252 ** 0.5)
                           if len(returns) > 1 and returns.std() else 0.0)
                _factors = {
                    'ret': max(-1.0, min(1.0, ret / 100.0)),
                    'up_ratio': up_ratio / 100.0,
                    'mdd': -max_drawdown / 100.0,
                    'vol': -min(volatility / 100.0, 1.0),
                    'turnover': 0.0,
                    'volatility_vol': 0.0,
                    'skew': max(-1.0, min(1.0, float(returns.skew() or 0.0))) if len(returns) > 2 else 0.0,
                    'sharpe': max(-1.0, min(1.0, float(_sharpe) / 3.0)),
                }
                _wsum = sum(abs(float(_w.get(k, 0) or 0)) for k in _factors)
                if _wsum > 0:
                    stat['加权评分'] = round(sum(
                        _factors[k] * float(_w.get(k, 0) or 0) for k in _factors) / _wsum, 4)
                if -max_drawdown <= _cfg.get('max_drawdown', -15):
                    stat['回撤判定'] = f"回撤超阈值（{_cfg.get('max_drawdown', -15)}%）"
            except Exception as _e:
                logger.debug(f"区间统计设置读取失败: {_e}")

            # 显示统计对话框
            from gui.dialogs.interval_stat_dialog import IntervalStatDialog
            dlg = IntervalStatDialog(sub, stat, self._root_frame)
            dlg.setWindowTitle("区间统计")
            dlg.exec_()

        except Exception as e:
            logger.error(f"Failed to show stat dialog: {e}")
            show_user_error(self._root_frame, "区间统计错误", e, context='', level='critical')

    def resizeEvent(self, event):
        """窗口大小改变事件处理"""
        super().resizeEvent(event)
        self._update_responsive_layout()

    def _update_responsive_layout(self):
        """更新响应式布局"""
        try:
            window_width = self.width()
            window_height = self.height()

            logger.debug(f"MiddlePanel 响应式布局更新: {window_width}x{window_height}")

            # 更新进度条高度
            progress_bar = self.get_widget('progress_bar')
            if progress_bar:
                progress_height = max(8, int(window_height * 0.015))
                progress_bar.setFixedHeight(progress_height)

            # 更新图表区域
            chart_canvas = self.get_widget('chart_canvas')
            if chart_canvas:
                chart_canvas.setMinimumSize(int(window_width * 0.5), int(window_height * 0.6))

        except Exception as e:
            logger.error(f"更新响应式布局失败: {e}")

    def _do_dispose(self) -> None:
        """清理资源"""
        try:
            # R295: 停止分时实时轮询定时器，避免面板销毁后回调残留
            _timer = self.__dict__.get('_intraday_timer')
            if _timer is not None:
                _timer.stop()

            # 停止加载线程
            if hasattr(self, '_loader_thread') and self._loader_thread and self._loader_thread.isRunning():
                logger.info("Stopping chart data loader thread...")
                self._loader_thread.quit()

                # 等待线程正常退出
                if not self._loader_thread.wait(5000):  # 等待5秒
                    logger.warning(
                        "Thread did not quit gracefully, terminating...")
                    self._loader_thread.terminate()
                    self._loader_thread.wait()

                self._loader_thread.deleteLater()
                self._loader_thread = None

            # 清理图表数据
            self._chart_data = None

            # 调用父类清理
            super()._do_dispose()

            logger.info("Middle panel disposed")

        except Exception as e:
            logger.error(f"Failed to dispose middle panel: {e}")
            raise  # 释放失败上抛,基类不置终态可重试
