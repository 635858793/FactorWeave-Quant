"""
图表控件模块 - 基于Mixin模式的重构版本

该模块使用Mixin模式将原有的长文件拆分为多个功能模块，
提高代码的可维护性和可扩展性。
"""

import numpy as np
import pandas as pd
import time
from core.metrics.app_metrics_service import measure
from optimization.progressive_loading_manager import load_chart_progressive, get_progressive_loader
from gui.widgets.async_data_processor import AsyncDataProcessor
from utils.config_manager import ConfigManager
from loguru import logger

# 延迟导入主题管理器，避免在模块级别导入时崩溃
THEME_MANAGER_AVAILABLE = False
get_theme_manager = None

def _import_theme_manager():
    """延迟导入主题管理器"""
    global THEME_MANAGER_AVAILABLE, get_theme_manager
    if not THEME_MANAGER_AVAILABLE:
        try:
            from utils.theme import get_theme_manager as _get_theme_manager
            get_theme_manager = _get_theme_manager
            THEME_MANAGER_AVAILABLE = True
            logger.info("主题管理器模块导入成功")
        except Exception as e:
            logger.warning(f"导入主题管理器失败: {e}")
from .chart_mixins import (
    BaseMixin, UIMixin, RenderingMixin, IndicatorMixin,
    CrosshairMixin, InteractionMixin, ZoomMixin,
    SignalMixin, ExportMixin, UtilityMixin
)
from core.events import PatternSignalsDisplayEvent
import traceback
from collections import deque
from typing import Optional, List, Dict, Any
from PyQt5.QtCore import pyqtSignal, QTimer, QMutex, QMutexLocker, Qt
from PyQt5.QtWidgets import QWidget

logger = logger

BACKTEST_METRICS_MAX = 1000  # 回测指标缓冲容量上限(add_data/增量路径共用)


def _metric_or_nan(v):
    """缺失/bool/非有限指标=>NaN断线,不画0线冒充真实值。"""
    import math as _m
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not _m.isfinite(v):
        return float('nan')
    return float(v)

# 导入所有Mixin模块

# 导入依赖

# 导入新的全局加载器

# 导入指标收集


class ChartWidget(QWidget, BaseMixin, UIMixin, RenderingMixin, IndicatorMixin,
                  CrosshairMixin, InteractionMixin, ZoomMixin, SignalMixin,
                  ExportMixin, UtilityMixin):
    """图表控件类 - 使用Mixin模式拆分功能模块"""

    # 定义信号
    period_changed = pyqtSignal(str)  # 周期变更信号
    indicator_changed = pyqtSignal(str)  # 指标变更信号
    chart_updated = pyqtSignal(dict)  # 图表更新信号
    error_occurred = pyqtSignal(str)  # 错误信号
    zoom_changed = pyqtSignal(float)  # 缩放变更信号
    request_stat_dialog = pyqtSignal(tuple)  # (start_idx, end_idx)
    pattern_selected = pyqtSignal(int)  # 新增：主图高亮信号，参数为K线索引
    chart_type_changed = pyqtSignal(str)  # 新增：图表类型变更信号
    time_range_changed = pyqtSignal(str)  # 新增：时间范围变更信号
    region_indicator_selected = pyqtSignal(str, object)  # R283+: (region, indicator_names: list) 指标区菜单多选指标

    BACKTEST_METRICS_MAX = BACKTEST_METRICS_MAX

    # 渐进式加载信号
    progressive_loading_progress = pyqtSignal(int, str)  # 进度, 阶段名称
    progressive_loading_complete = pyqtSignal()  # 加载完成

    def __init__(self, parent=None, coordinator=None, config_manager: Optional[ConfigManager] = None,
                 theme_manager=None, data_manager=None, chart_id: str = None):
        """初始化图表控件

        Args:
            parent: Parent widget
            coordinator: The application coordinator
            config_manager: Optional ConfigManager instance to use
            theme_manager: Optional theme manager to use
            data_manager: Optional data manager to use
            chart_id: 唯一的图表ID
        """
        try:
            # 1. 初始化父类和基础属性（包括所有Mixin）
            super().__init__(parent)
            self.setAcceptDrops(True)  # 确保控件能接收拖拽

            # 2. 初始化管理器
            self.coordinator = coordinator
            self.event_bus = coordinator.event_bus if coordinator else None
            self.config_manager = config_manager or ConfigManager()
            
            # 延迟导入并初始化主题管理器
            _import_theme_manager()
            self.theme_manager = None
            if THEME_MANAGER_AVAILABLE:
                try:
                    self.theme_manager = theme_manager or get_theme_manager(self.config_manager)
                except Exception as e:
                    logger.warning(f"获取ThemeManager失败: {e}")
            
            # 纯Loguru架构，移除log_manager依赖
            logger.info("ChartWidget __init__: 开始初始化...")

            self.data_manager = data_manager
            self.chart_id = chart_id or f"chart_{int(time.time() * 1000)}"

            # 3. 初始化非UI的核心变量
            self.current_kdata = None
            self.current_signals = []
            self.current_period = 'D'
            self._update_lock = QMutex()
            self._render_lock = QMutex()
            self._update_queue = deque(maxlen=100)  # 上限防主线程卡住无界积压大对象
            self._update_queue_capacity = 100
            self._update_queue_dropped_count = 0
            self._update_queue_overflow = False
            self.crosshair_enabled = True
            self.active_indicators = None  # 初始化为None，用于区分"未设置"vs"用户设置"
            logger.info(f"ChartWidget __init__: crosshair_enabled 设置为 {self.crosshair_enabled}")

            # 4. 初始化UI (调用UIMixin中的init_ui)
            # 这一步会创建 self.canvas, self.figure, self.price_ax 等
            logger.info("ChartWidget __init__: 即将调用 init_ui()...")
            self.init_ui()
            logger.info("ChartWidget __init__: init_ui() 调用完成。")

            # 5. 在UI元素创建后，显式初始化RenderingMixin（用于修复性能优化器初始化问题）
            logger.info("ChartWidget __init__: 正在初始化 RenderingMixin...")
            for base in self.__class__.__mro__:
                if base.__name__ == 'RenderingMixin':
                    base.__init__(self)
                    break
            logger.info("ChartWidget __init__: RenderingMixin 初始化完成")

            # 6. 在UI元素创建后，再初始化依赖它们的Mixin
            # 直接调用Mixin的__init__是错误的，应该由super()自动处理
            # CrosshairMixin.__init__(self)
            # InteractionMixin.__init__(self)
            # ZoomMixin.__init__(self)

            # 正确的做法是，在UI初始化后，调用需要设置的Mixin方法
            logger.info(f"ChartWidget __init__: 准备检查是否启用十字光标，值为: {self.crosshair_enabled}")
            if self.crosshair_enabled:
                logger.info("ChartWidget __init__: 条件满足，即将调用 enable_crosshair()...")
                self.enable_crosshair()
                logger.info("ChartWidget __init__: enable_crosshair() 调用完成。")
            else:
                logger.warning("ChartWidget __init__: 十字光标未启用，跳过调用 enable_crosshair()")

            def _get_cache():
                try:
                    from core.services.unified_cache_provider import get_unified_cache_provider
                    return get_unified_cache_provider().get_cache_service()
                except ImportError:
                    return None
            
            self.cache_manager = _get_cache()
            self.setAttribute(Qt.WA_OpaquePaintEvent)
            self.setAttribute(Qt.WA_NoSystemBackground)
            self.setAutoFillBackground(True)

            # 使用统一的WebGPU渲染器（自动包含降级功能）
            try:
                from optimization.webgpu_chart_renderer import get_webgpu_chart_renderer
                self.renderer = get_webgpu_chart_renderer()
                logger.info("使用WebGPU图表渲染器")

                # 连接WebGPU特有信号
                if hasattr(self.renderer, 'webgpu_status_changed'):
                    self.renderer.webgpu_status_changed.connect(self._on_webgpu_status_changed)
                if hasattr(self.renderer, 'backend_switched'):
                    self.renderer.backend_switched.connect(self._on_backend_switched)

            except (ImportError, Exception) as e:
                # 降级到传统渲染器（从优化的全局获取）
                logger.warning(f"WebGPU渲染器不可用，使用传统渲染器: {e}")
                try:
                    from optimization.chart_renderer import get_chart_renderer
                    self.renderer = get_chart_renderer()
                except (ImportError, Exception) as fallback_error:
                    # 最后降级方案：创建基础渲染器
                    logger.error(f"全局渲染器也不可用，创建基础实例: {fallback_error}")
                    from optimization.chart_renderer import ChartRenderer
                    self.renderer = ChartRenderer(max_workers=4, enable_progressive=True)

            # 连接通用信号
            self.renderer.render_progress.connect(self._on_render_progress)
            self.renderer.render_complete.connect(self._on_render_complete)
            self.renderer.render_error.connect(self._on_render_error)

            # 9. 初始化性能优化器
            self._init_performance_optimizer()

            # 7. 应用初始主题
            self._apply_initial_theme()

            # 8. 绑定事件
            self._bind_events()

            logger.info("图表控件初始化完成")

        except Exception as e:
            error_msg = f"初始化失败: {str(e)}"
            if True:  # 使用Loguru日志
                logger.error(f"{error_msg}\n{traceback.format_exc()}")
            else:
                logger.info(f"ChartWidget初始化错误: {error_msg}\n{traceback.format_exc()}")
            if hasattr(self, 'error_occurred'):
                self.error_occurred.emit(error_msg)

    def _bind_events(self):
        """绑定所有事件监听"""
        try:
            if hasattr(self, 'event_bus') and self.event_bus:
                self.event_bus.subscribe(PatternSignalsDisplayEvent, self._handle_pattern_signals_display)
                # HV6：tick 增量渲染（bar 内更新末根 K 线，避免每 tick 全量重绘）
                if hasattr(self, '_on_tick_event'):
                    from core.events.event_bus import TickDataEvent
                    self.event_bus.subscribe(TickDataEvent, self._on_tick_event)
                logger.info("成功订阅 PatternSignalsDisplayEvent + TickDataEvent")
            else:
                logger.debug("event_bus 不可用，跳过事件订阅（独立模式运行）")
                # 在独立模式下，不需要事件总线
        except Exception as e:
            logger.debug(f"事件订阅失败（独立模式下正常）: {e}")


    def _handle_pattern_signals_display(self, event: PatternSignalsDisplayEvent):
        try:
            indices = tuple(getattr(event, 'all_signal_indices', ()) or ())
            data = getattr(event, 'pattern_data', None)
            version = getattr(data, 'version', None) if data is not None else None
            if version is None and isinstance(data, dict):
                version = data.get('version') or data.get('timestamp')
            request_key = (event.pattern_name, event.analysis_type,
                           event.highlighted_signal_index, indices, str(version))
            if getattr(self, '_last_pattern_request_key', None) == request_key and                     getattr(self, '_pattern_render_timer', None) is not None and                     self._pattern_render_timer.isActive():
                return  # 仅防抖窗口内去重，绘制后可再次请求
            self._last_pattern_request_key = request_key
            self._pending_pattern_event = event
            timer = getattr(self, '_pattern_render_timer', None)
            if timer is None:
                timer = QTimer(self)
                timer.setSingleShot(True)
                timer.timeout.connect(self._flush_pattern_signals)
                self._pattern_render_timer = timer
            timer.start(50)  # 重启即防抖（singleShot 静态方法无返回值、不可取消）
        except Exception as e:
            logger.error(f"调度形态信号绘制失败: {e}")

    def _flush_pattern_signals(self):
        event = getattr(self, '_pending_pattern_event', None)
        self._pending_pattern_event = None
        self._last_pattern_request_key = None
        if event is not None:
            self._do_draw_pattern_signals(event)

    def _do_draw_pattern_signals(self, event: PatternSignalsDisplayEvent):
        """实际执行形态信号绘制（在主线程中）"""
        try:
            logger.info(f"收到 PatternSignalsDisplayEvent: {event.pattern_name}, "
                        f"高亮索引: {event.highlighted_signal_index}, "
                        f"算法类型: {event.analysis_type}, "
                        f"共 {len(event.all_signal_indices)} 个信号, "
                        f"pattern_data: {bool(event.pattern_data)}")

            # 调用SignalMixin中的方法来绘制信号
            if hasattr(self, 'draw_pattern_signals'):
                self.draw_pattern_signals(
                    event.all_signal_indices,
                    event.highlighted_signal_index,
                    event.pattern_name,
                    event.analysis_type,
                    event.pattern_data
                )
            else:
                logger.warning("ChartWidget 中缺少 draw_pattern_signals 方法，无法绘制形态信号。")

        except Exception as e:
            logger.error(f"处理 PatternSignalsDisplayEvent 失败: {e}")
            logger.error(traceback.format_exc())

    # 删除mouseMoveEvent，因为matplotlib的canvas会自动处理事件
    # def mouseMoveEvent(self, event):
    #     """处理鼠标移动事件，用于触发十字光标"""
    #     # Manually trigger the 'motion_notify_event' for the crosshair
    #     if hasattr(self, 'canvas') and hasattr(self.canvas, 'callbacks'):
    #         self.canvas.callbacks.process('motion_notify_event', event)
    #     super().mouseMoveEvent(event)

    def dragEnterEvent(self, event):
        """处理拖拽进入事件"""
        if event.mimeData().hasUrls():
            event.acceptProposedAction()


    def _process_update_queue(self):
        if getattr(self, '_processing_update_queue', False):
            return
        self._processing_update_queue = True
        try:
            while True:
                with QMutexLocker(self._update_lock):
                    if not self._update_queue:
                        break
                    update_func, args = self._update_queue.popleft() if hasattr(self._update_queue, 'popleft') else self._update_queue.pop(0)
                try:
                    update_func(*args)
                except Exception as e:
                    logger.error(f"更新任务执行失败: {e}")
        finally:
            self._processing_update_queue = False


    def queue_update(self, update_func, *args) -> bool:
        """入队更新任务,返回是否成功;队列满拒绝新任务不静默丢最旧。

        满/非法时计数 _update_queue_dropped_count、置
        _update_queue_overflow 状态标记并记日志,调用方可据返回值处理。
        """
        if not callable(update_func):
            self._update_queue_dropped_count = self.__dict__.get(
                '_update_queue_dropped_count', 0) + 1
            self._update_queue_overflow = True
            logger.warning(f"queue_update 拒绝非可调用任务: {update_func!r}")
            return False
        with QMutexLocker(self._update_lock):
            capacity = getattr(self._update_queue, 'maxlen', None) or getattr(
                self, '_update_queue_capacity', 100)
            if len(self._update_queue) >= capacity:
                self._update_queue_dropped_count = self.__dict__.get(
                    '_update_queue_dropped_count', 0) + 1
                self._update_queue_overflow = True
                logger.warning(
                    f"queue_update 队列已满({capacity}),拒绝新任务,"
                    f"累计拒绝 {self._update_queue_dropped_count} 个")
                return False
            self._update_queue.append((update_func, args))
        # 此前只入队无人消费（add_indicator 永不执行）：调度主线程处理
        try:
            QTimer.singleShot(0, self._process_update_queue)
        except Exception:
            self._process_update_queue()
        return True

    def update_loading_progress(self, value: int, message: str = None):
        """更新加载进度，保证数值安全"""
        value = max(0, min(100, int(value)))
        if hasattr(self, 'loading_dialog'):
            self.loading_dialog.setValue(value)
            if message:
                self.loading_dialog.setLabelText(message)

    def set_loading_progress_error(self, message="渲染失败"):
        """设置加载进度错误"""
        if hasattr(self, 'loading_dialog'):
            self.loading_dialog.setLabelText(message)
            self.loading_dialog.setStyleSheet("QProgressBar { color: red; }")

    def close_loading_dialog(self):
        """关闭加载对话框"""
        if hasattr(self, 'loading_dialog') and self.loading_dialog:
            self.loading_dialog.close()

    @measure("chart.refresh")
    def refresh(self) -> None:
        """刷新图表"""
        try:
            logger.info("刷新图表")
            with QMutexLocker(self._render_lock):
                if hasattr(self, 'current_kdata') and self.current_kdata is not None:
                    # 使用update_chart方法而不是直接调用renderer.render
                    self.update_chart({
                        'kdata': self.current_kdata,
                        'indicators_data': {}  # builtin指标会自己计算
                    })
                else:
                    logger.error("刷新图表失败: K线数据不存在")
                    self.error_occurred.emit("刷新图表失败: K线数据不存在")
                    self.show_no_data("无数据")
        except Exception as e:
            logger.error(f"刷新图表失败: {str(e)}")
            self.error_occurred.emit(f"刷新图表失败: {str(e)}")
            # 确保错误情况下也显示错误提示
            self.show_no_data(f"刷新失败: {str(e)}")

    @measure("chart.update")
    def update_chart(self, data: dict = None) -> None:
        """更新图表数据

        Args:
            data: 图表数据字典
        """
        try:
            # 调用RenderingMixin中的update_chart方法
            super().update_chart(data)
            logger.debug("十字光标重置已由rendering_mixin统一处理（性能优化）")

        except Exception as e:
            if True:  # 使用Loguru日志
                logger.error(f"更新图表失败: {e}")
            self.error_occurred.emit(f"更新图表失败: {e}")

    @measure("chart.update")
    def update(self, *args, **kwargs) -> None:
        """更新图表；带区域参数时走 QWidget.update 原生签名。"""
        if args or kwargs:
            return super().update(*args, **kwargs)
        try:
            if self.canvas:
                self.canvas.draw_idle()

            # 性能优化：延迟十字光标重置 - 避免重复调用
            # 十字光标重置已在rendering_mixin中统一处理
            # if hasattr(self, 'reset_crosshair'):
            #     self.reset_crosshair()
            #     logger.info("已重置十字光标状态")
            logger.debug("十字光标重置已由rendering_mixin统一处理（性能优化）")
        except Exception as e:
            if True:  # 使用Loguru日志
                logger.error(f"更新图表失败: {e}")
            self.error_occurred.emit(f"更新图表失败: {e}")

    @measure("chart.reload")
    def reload(self) -> None:
        """重新加载图表数据"""
        try:
            logger.info("重新加载图表数据")
            if self.cache_manager:
                self.cache_manager.clear_namespace("chart_widget")
            self.load_data(self.current_stock_code, self.current_period)
        except Exception as e:
            logger.error(f"重新加载图表数据失败: {str(e)}")
            self.error_occurred.emit(f"重新加载图表数据失败: {str(e)}")

    def load_data(self, stock_code: str = None, time_range: int = 365, force_reload: bool = False) -> None:
        if not stock_code:
            stock_code = getattr(self, '_current_stock_code', None)
        if not stock_code:
            logger.warning("ChartWidget.load_data: 无股票代码")
            return
        from core.coordinators.main_window_coordinator import MainWindowCoordinator
        coordinator = MainWindowCoordinator.get_instance()
        if coordinator and hasattr(coordinator, 'request_chart_data'):
            coordinator.request_chart_data(stock_code, time_range, force_reload)
        else:
            logger.warning("ChartWidget.load_data: 无法获取coordinator")

    def _on_render_progress(self, progress: int, message: str):
        """处理渲染进度"""
        self.update_loading_progress(progress, message)

    def _on_render_complete(self):
        """处理渲染完成"""
        self.close_loading_dialog()

    def _on_render_error(self, error: str):
        """处理渲染错误"""
        self.error_occurred.emit(error)
        self.close_loading_dialog()

    def _on_webgpu_status_changed(self, status: str, details: dict):
        """处理WebGPU状态变化"""
        if True:  # 使用Loguru日志
            logger.info(f"WebGPU状态变化: {status}")

        # 可以在这里添加UI状态指示
        if status == "error":
            self.error_occurred.emit(f"WebGPU错误: {details.get('error', '未知错误')}")
        elif status == "fallback":
            if True:  # 使用Loguru日志
                logger.info("WebGPU已降级，继续使用后备渲染")

    def _on_backend_switched(self, old_backend: str, new_backend: str):
        """处理后端切换"""
        if True:  # 使用Loguru日志
            logger.info(f"渲染后端切换: {old_backend} → {new_backend}")

    def _init_performance_optimizer(self):
        """初始化高级性能优化器"""
        try:
            # 使用统一入口（推荐方式）
            from core.services import get_performance_coordinator, get_advanced_analytics
            
            # 从统一入口获取性能协调器（完整版）
            self.performance_coordinator = get_performance_coordinator()
            
            # 检查是否已经启动监控（避免重复启动）
            already_running = False
            if hasattr(self.performance_coordinator, 'monitor_thread'):
                already_running = getattr(self.performance_coordinator, 'monitor_thread', None) is not None
            
            # 初始化监控器（只在未启动时）
            if not already_running and hasattr(self.performance_coordinator, 'initialize_monitors'):
                if self.performance_coordinator.initialize_monitors():
                    logger.info("性能监控器初始化成功")
                    
                    # 启动性能监控
                    if hasattr(self.performance_coordinator, 'start_monitoring'):
                        self.performance_coordinator.start_monitoring(interval=1.0)
                else:
                    logger.warning("性能监控器初始化失败")
            elif already_running:
                logger.info("性能监控器已运行，跳过重复启动")
            
            # 从统一入口获取高级性能分析器
            self.performance_analytics = get_advanced_analytics()
            
            # 创建高级性能优化器（使用不同的属性名避免冲突）
            try:
                from core.advanced_optimization.performance.performance_optimization_integration import (
                    PerformanceOptimizer, RenderOptimizationConfig, RenderOptimizationLevel
                )
                self._advanced_performance_optimizer = PerformanceOptimizer(
                    coordinator=self.performance_coordinator,
                    analytics=self.performance_analytics,
                    config=RenderOptimizationConfig(
                        optimization_level=RenderOptimizationLevel.BALANCED,
                        target_fps=60,
                        enable_adaptive_quality=True,
                        enable_predictive_optimization=True,
                        enable_anomaly_response=True
                    )
                )
                
                # 注册渲染参数更新回调
                self._advanced_performance_optimizer.add_render_parameters_callback(
                    self._on_render_parameters_updated
                )
                
                # 启动性能优化
                self._advanced_performance_optimizer.start_optimization()
                
                logger.info("高级性能优化器集成成功（使用统一入口）")
            except ImportError as e:
                logger.warning(f"性能优化模块不可用，跳过: {e}")
                self._advanced_performance_optimizer = None
                
        except ImportError as e:
            logger.warning(f"深度分析框架不可用，跳过性能优化器集成: {e}")
            self._advanced_performance_optimizer = None
            self.performance_analytics = None
            self.performance_coordinator = None
        except Exception as e:
            logger.error(f"性能优化器初始化失败: {e}")
            self._advanced_performance_optimizer = None
            self.performance_analytics = None
            self.performance_coordinator = None

    def _on_render_parameters_updated(self, parameters, quality: str, fps_limit: int):
        """处理渲染参数更新回调"""
        try:
            logger.info(f"渲染参数已更新: 质量={quality}, FPS限制: {fps_limit}")
            
            # 通知渲染器更新参数
            if hasattr(self, 'renderer') and self.renderer:
                if hasattr(self.renderer, 'update_render_parameters'):
                    self.renderer.update_render_parameters(parameters)
            
            # 更新ChartWidget的状态
            self._current_render_quality = quality
            self._current_fps_limit = fps_limit
            
            # 发出参数更新信号
            self.chart_updated.emit({
                'type': 'render_parameters_updated',
                'quality': quality,
                'fps_limit': fps_limit,
                'parameters': parameters.__dict__ if hasattr(parameters, '__dict__') else str(parameters)
            })
            
        except Exception as e:
            logger.error(f"处理渲染参数更新失败: {e}")

        # 可以在这里添加UI提示用户后端已切换

    def set_kdata(self, kdata, indicators: List[Dict] = None, enable_progressive: bool = None):
        """设置K线数据并触发图表更新

        Args:
            kdata: K线数据
            indicators: 指标列表
            enable_progressive: 是否启用渐进式加载（覆盖全局配置）
        """
        with QMutexLocker(self._update_lock):
            if kdata is None or kdata.empty:
                logger.warning("set_kdata: kdata为空, 清空图表")
                self.clear_chart()
                return

            self.kdata = kdata.copy()
            self.indicators = __import__('copy').deepcopy(indicators or [])
            self._is_updating = True

            # 确定是否启用渐进式加载
            use_progressive = enable_progressive if enable_progressive is not None else self.is_progressive_loading_enabled

            if use_progressive:
                # 使用新的全局加载器，并明确定义加载阶段
                logger.info("使用全局渐进式加载器更新图表（带阶段配置）...")

                loading_stages = [
                    {'name': 'K线和主图', 'priority': 'CRITICAL'},
                    {'name': '成交量', 'priority': 'HIGH'},
                    {'name': '技术指标', 'priority': 'NORMAL'},
                ]

                load_chart_progressive(
                    self, self.kdata, self.indicators, stages=loading_stages)
            else:
                # 传统同步加载
                logger.info("使用同步方式更新图表...")
                self.update()

            self._is_updating = False

    def enable_progressive_loading(self, enabled: bool):
        """启用或禁用渐进式加载

        Args:
            enabled: 是否启用
        """
        self.is_progressive_loading_enabled = enabled
        if not enabled:
            # 如果禁用，取消当前的渐进式加载
            self.cancel_all_loading()

    @measure("chart.update_basic_kdata")
    def update_basic_kdata(self, kdata):
        """更新基础K线数据 - 高性能实现

        Args:
            kdata: K线数据，可以是DataFrame或字典
        """
        try:
            if True:  # 使用Loguru日志
                logger.info(f"开始更新基础K线数据: 类型={type(kdata)}")

            # 清除图表
            self.clear_chart()
            if True:  # 使用Loguru日志
                logger.info("已清除图表")

            # 处理不同的数据类型
            if isinstance(kdata, pd.DataFrame):
                # DataFrame直接使用
                if kdata.empty:
                    if True:  # 使用Loguru日志
                        logger.warning("K线数据为空DataFrame")
                    return

                # 修复：验证数据顺序（确保按时间升序排列）
                if 'datetime' in kdata.columns:
                    try:
                        datetime_series = pd.to_datetime(kdata['datetime'])
                        # 检查是否已排序
                        is_sorted = datetime_series.is_monotonic_increasing
                        if not is_sorted:
                            logger.warning("⚠️ K线数据未按时间升序排列，正在自动排序...")
                            kdata = kdata.sort_values(by='datetime', ascending=True).reset_index(drop=True)
                            datetime_series = pd.to_datetime(kdata['datetime'])
                            logger.info("K线数据已按时间升序排序")

                        # 修复：输出数据时间范围日志
                        time_min = datetime_series.min()
                        time_max = datetime_series.max()
                        time_span = time_max - time_min
                        logger.info(f"K线数据时间范围: {time_min.strftime('%Y-%m-%d %H:%M:%S')} ~ {time_max.strftime('%Y-%m-%d %H:%M:%S')} (跨度: {time_span.days}天)")

                        # 修复：验证数据完整性
                        missing_count = datetime_series.isna().sum()
                        if missing_count > 0:
                            logger.warning(f"⚠️ K线数据包含 {missing_count} 个缺失的datetime值")
                    except Exception as e:
                        logger.warning(f"⚠️ datetime列验证失败: {e}")

                self.current_kdata = kdata.copy()
                if True:  # 使用Loguru日志
                    logger.info(
                        f"K线数据形状: {kdata.shape}, 列: {list(kdata.columns)}")
            elif isinstance(kdata, dict):
                # 字典格式，尝试转换
                if 'data' in kdata and isinstance(kdata['data'], pd.DataFrame):
                    self.current_kdata = kdata['data'].copy()
                else:
                    # 尝试将整个字典转换为DataFrame
                    try:
                        self.current_kdata = pd.DataFrame([kdata])
                    except Exception as e:
                        if True:  # 使用Loguru日志
                            logger.error(f"无法将字典转换为DataFrame: {e}")
                        return
            elif isinstance(kdata, list):
                # 列表格式，转换为DataFrame
                if not kdata:
                    if True:  # 使用Loguru日志
                        logger.warning("K线数据为空列表")
                    return
                self.current_kdata = pd.DataFrame(kdata)
            else:
                if True:  # 使用Loguru日志
                    logger.error(f"不支持的K线数据类型: {type(kdata)}")
                return

            # R267: 完整数据源与渲染数据同步（增量推送路径不走update_chart，需在此保存完整数据）
            self._full_kdata = self.current_kdata

            # R292 B3：形态防御——增量推送/缓存等路径可能偶发传入索引形态
            # （datetime 在索引而非列），若不加处理，下方会走数字索引X轴 +
            # 渲染器 date2num(索引) 画蜡烛 → 蜡烛数值约 73 万级出视野，
            # 表现为偶发数据范围/展示错乱。此处统一还原为 datetime 列 + 数字索引。
            if 'datetime' not in self.current_kdata.columns and isinstance(
                    self.current_kdata.index, pd.DatetimeIndex):
                self.current_kdata['datetime'] = self.current_kdata.index
                self.current_kdata = self.current_kdata.reset_index(drop=True)
                self._full_kdata = self.current_kdata
                logger.info("R292防御: 检测到datetime在索引，已还原为列")

            # 获取样式
            style = self._get_chart_style()
            if True:  # 使用Loguru日志
                logger.info(f"获取样式: {style}")

            # 修复：使用datetime作为X轴（如果数据包含datetime列）
            use_datetime_axis = False
            x = None

            if 'datetime' in self.current_kdata.columns:
                try:
                    # 验证datetime列是否有效
                    datetime_series = pd.to_datetime(self.current_kdata['datetime'])
                    if datetime_series.notna().any():
                        use_datetime_axis = True
                        logger.info("使用datetime作为X轴")
                    else:
                        logger.warning("⚠️ datetime列全部为空，回退到数字索引X轴")
                except Exception as e:
                    logger.warning(f"⚠️ datetime列无效: {e}，回退到数字索引X轴")
            else:
                logger.info("ℹ️ 数据不包含datetime列，使用数字索引X轴（向后兼容）")

            # 渲染K线图（传递use_datetime_axis参数）
            if True:  # 使用Loguru日志
                logger.info(
                    f"调用renderer.render_candlesticks: price_ax={self.price_ax}, kdata形状={self.current_kdata.shape}, use_datetime_axis={use_datetime_axis}")
            self.renderer.render_candlesticks(
                self.price_ax, self.current_kdata, style, x=x, use_datetime_axis=use_datetime_axis)
            if True:  # 使用Loguru日志
                logger.info("K线绘制完成")

            # 设置Y轴范围
            ymin = float(self.current_kdata['low'].min())
            ymax = float(self.current_kdata['high'].max())
            margin = (ymax - ymin) * 0.05  # 5% 边距
            self.price_ax.set_ylim(ymin - margin, ymax + margin)
            if True:  # 使用Loguru日志
                logger.info(f"设置Y轴范围: {ymin - margin} - {ymax + margin}")

            # R292 修复：X轴范围必须与渲染器蜡烛坐标一致。
            # 渲染器（GPU arange / CPU fallback）均以 0~N-1 序号画蜡烛，
            # 此前此处对 datetime 轴设置 mdates.date2num（约 73 万级）的 xlim，
            # 与蜡烛坐标完全错位 → 渐进式加载路径 K 线不可见/展示错乱。
            # 统一为数字序号范围，并按 _safe_format_date 生成日期刻度标签。
            n = len(self.current_kdata)
            self.price_ax.set_xlim(-0.5, n - 0.5)
            if use_datetime_axis:
                try:
                    step = max(1, n // 8)
                    xticks = np.arange(0, n, step)
                    xticklabels = [self._safe_format_date(
                        self.current_kdata.iloc[i], i, self.current_kdata,
                        getattr(self, 'current_period', None)) for i in xticks]
                    self.price_ax.set_xticks(xticks)
                    if len(xticks) == len(xticklabels):
                        self.price_ax.set_xticklabels(
                            xticklabels, rotation=30, fontsize=8)
                    else:
                        min_len = min(len(xticks), len(xticklabels))
                        self.price_ax.set_xticks(xticks[:min_len])
                        self.price_ax.set_xticklabels(
                            xticklabels[:min_len], rotation=30, fontsize=8)
                except Exception as e:
                    logger.warning(f"⚠️ 设置X轴日期标签失败: {e}，使用autoscale_view()")
                    self.price_ax.autoscale_view()

            # 更新画布
            if True:  # 使用Loguru日志
                logger.info("更新画布")
            self.canvas.draw_idle()

            # 性能优化：延迟十字光标重置 - 已在rendering_mixin中处理
            # 不再在这里重复重置，避免重复调用开销
            # if hasattr(self, 'reset_crosshair'):
            #     self.reset_crosshair()
            #     logger.info("已重置十字光标状态")
            logger.debug("十字光标重置已由rendering_mixin统一处理（性能优化）")

            if True:  # 使用Loguru日志
                logger.info("基础K线数据更新完成")

        except Exception as e:
            if True:  # 使用Loguru日志
                logger.error(f"更新基础K线数据失败: {str(e)}", exc_info=True)
            else:
                logger.info(f"更新基础K线数据失败: {str(e)}")

    @measure("chart.update_volume")
    def update_volume(self, kdata):
        """更新成交量数据（第二阶段渐进式加载）

        Args:
            kdata: K线数据DataFrame
        """
        try:
            # 增强对kdata的验证
            if kdata is None:
                logger.warning("更新成交量: K线数据为空")
                return

            if not isinstance(kdata, pd.DataFrame):
                logger.warning(f"更新成交量: K线数据格式错误: {type(kdata)}")
                return

            if kdata.empty or not hasattr(self, 'volume_ax'):
                return

            # 确保包含volume列
            if 'volume' not in kdata.columns:
                logger.warning("更新成交量: K线数据缺少volume列")
                return

            # 获取样式
            style = self._get_chart_style()

            # 修复：使用datetime作为X轴（与K线图保持一致）
            use_datetime_axis = False
            x = None

            if 'datetime' in kdata.columns:
                try:
                    datetime_series = pd.to_datetime(kdata['datetime'])
                    if datetime_series.notna().any():
                        use_datetime_axis = True
                        logger.debug("成交量使用datetime作为X轴")
                except Exception as e:
                    logger.warning(f"⚠️ 成交量datetime列无效: {e}，回退到数字索引X轴")
            else:
                logger.debug("ℹ️ 成交量数据不包含datetime列，使用数字索引X轴（向后兼容）")

            # 绘制成交量（传递use_datetime_axis参数）
            self.renderer.render_volume(self.volume_ax, kdata, style, x=x, use_datetime_axis=use_datetime_axis)

            # 更新画布
            self.canvas.draw_idle()

        except Exception as e:
            logger.error(f"更新成交量数据失败: {str(e)}")
            self.error_occurred.emit(f"更新成交量数据失败: {str(e)}")

    @measure("chart.update_indicators")
    def update_indicators(self, kdata, indicators):
        """更新指标数据（第三和第四阶段渐进式加载）

        Args:
            kdata: K线数据DataFrame
            indicators: 指标数据字典
        """
        try:
            # 增强对kdata的验证
            if kdata is None:
                logger.warning("更新指标: K线数据为空")
                return

            if not isinstance(kdata, pd.DataFrame):
                logger.warning(f"更新指标: K线数据格式错误: {type(kdata)}")
                return

            if kdata.empty or not indicators:
                return

            if not hasattr(self, 'indicator_ax'):
                return

            # 获取X轴范围
            x = np.arange(len(kdata))

            # 绘制所有指标
            for name, data in indicators.items():
                try:
                    # 处理不同类型的指标数据
                    if isinstance(data, tuple):
                        # 多线指标（如MACD）
                        for i, series in enumerate(data):
                            if series is not None and not isinstance(series, (pd.Series, np.ndarray)):
                                continue
                            style = self._get_indicator_style(name, i)
                            if len(series) > 0:  # 添加长度检查
                                self.renderer.render_line(
                                    self.indicator_ax, series, style, x=x[-len(series):])
                    elif isinstance(data, (pd.Series, np.ndarray)):
                        # 单线指标
                        style = self._get_indicator_style(name)
                        if len(data) > 0:  # 添加长度检查
                            self.renderer.render_line(
                                self.indicator_ax, data, style, x=x[-len(data):])
                except Exception as e:
                    logger.warning(f"绘制指标 {name} 失败: {str(e)}")

            # 更新画布
            self.canvas.draw_idle()

        except Exception as e:
            logger.error(f"更新指标数据失败: {str(e)}")
            self.error_occurred.emit(f"更新指标数据失败: {str(e)}")

    def update_canvas(self):
        # iter178: 此前调用不存在方法渲染回调必崩
        _c=getattr(self,'canvas',None)
        if _c is not None and hasattr(_c,'draw_idle'):
            _c.draw_idle()
            return True
        return False

    def _on_priority_render_complete(self, task_id: str, result):
        """处理优先级渲染完成事件"""
        logger.debug(f"接收到优先级渲染完成信号: {task_id}")
        self.update_canvas()

    def cancel_all_loading(self):
        """取消所有加载任务"""
        try:
            # 调用全局加载器的取消功能
            loader = get_progressive_loader()
            if loader:
                loader.cancel_all_tasks()
                logger.info("已请求取消所有加载任务")

            # 同样取消渲染器中的任务
            if hasattr(self, 'renderer') and hasattr(self.renderer, 'cancel_low_priority_tasks'):
                self.renderer.cancel_low_priority_tasks()
                logger.info("已请求取消渲染器中的低优先级任务")

        except Exception as e:
            logger.error(f"取消加载时发生错误: {str(e)}")

    def get_loading_performance_stats(self) -> Dict[str, Any]:
        """获取加载性能统计信息"""
        try:
            loader = get_progressive_loader()
            if loader:
                return loader.get_loading_status()
            else:
                return {"error": "Progressive loader not initialized"}
        except Exception as e:
            logger.error(f"获取加载状态时出错: {str(e)}")
            return {"error": str(e)}

    def set_chart_type(self, chart_type: str):
        """设置图表类型"""
        try:
            # 存储图表类型
            self.chart_type = chart_type

            # 发射信号
            self.chart_type_changed.emit(chart_type)

            # 根据图表类型调整显示
            if chart_type == 'multi_panel':
                logger.debug("设置为多面板图表模式")
            elif chart_type == 'single_panel':
                logger.debug("设置为单面板图表模式")
            elif chart_type == 'candlestick':
                logger.debug("设置为K线图模式")
            else:
                logger.debug(f"设置图表类型为: {chart_type}")

        except Exception as e:
            logger.error(f"设置图表类型失败: {e}")

    def get_chart_type(self) -> str:
        """获取当前图表类型"""
        return getattr(self, 'chart_type', 'candlestick')

    def enable_real_time_update(self, enabled: bool):
        """启用/禁用实时更新"""
        try:
            self.real_time_update_enabled = enabled
            if enabled:
                logger.debug("启用实时更新")
            else:
                logger.debug("禁用实时更新")
        except Exception as e:
            logger.error(f"设置实时更新失败: {e}")

    def update_data(self, data):
        """更新图表数据

        Args:
            data: 数据，可以是DataFrame或其他格式
        """
        try:
            if data is not None and not data.empty:
                # 如果数据是DataFrame，尝试更新K线数据
                if hasattr(data, 'columns'):
                    # 检查是否包含K线数据的必要列
                    required_columns = ['open', 'high', 'low', 'close']
                    if all(col in data.columns for col in required_columns):
                        self.update_basic_kdata(data)
                        logger.debug(f"更新K线数据成功，数据行数: {len(data)}")
                    else:
                        # 如果不是K线数据，使用通用更新方式
                        self.update()
                        logger.debug(f"更新图表数据成功，数据类型: {type(data)}")
                else:
                    # 非DataFrame数据，使用通用更新方法
                    self.update()
                    logger.debug("使用通用方法更新图表")
            else:
                logger.debug("数据为空，跳过图表更新")
        except Exception as e:
            logger.error(f"更新图表数据失败: {e}")
            # 降级到基础更新
            try:
                self.update()
            except Exception as fallback_e:
                logger.error(f"降级更新也失败: {fallback_e}")

    def _append_backtest_metrics(self, batch):
        """共用容量上限:增量路径不得绕1000点上限。"""
        if not hasattr(self, '_backtest_metrics') or not isinstance(self._backtest_metrics, list):
            self._backtest_metrics = []
        if isinstance(batch, dict):
            batch = [batch]
        self._backtest_metrics.extend(batch or [])
        if len(self._backtest_metrics) > BACKTEST_METRICS_MAX:
            self._backtest_metrics = self._backtest_metrics[-BACKTEST_METRICS_MAX:]
        return self._backtest_metrics

    def add_data(self, data):
        """添加实时数据到图表（专业回测监控使用）

        Args:
            data: 监控数据字典，包含timestamp和各种指标
        """
        try:
            if isinstance(data, dict):
                # 处理监控数据
                timestamp = data.get('timestamp')
                if timestamp is not None:
                    # 存储回测监控数据
                    self._append_backtest_metrics(data)

                    # Throttled redraw: _draw_backtest_charts is O(n)
                    # over the whole buffer, so redrawing on every
                    # add_data made streaming O(n^2). Coalesce bursts
                    # into at most one redraw per 100ms.
                    self._schedule_backtest_redraw()

                else:
                    logger.warning("监控数据缺少timestamp字段")
            else:
                logger.warning(f"add_data期望字典类型数据，收到: {type(data)}")

        except Exception as e:
            logger.error(f"添加图表数据失败: {e}")
            # 降级处理
            try:
                self.update()
            except Exception as fallback_e:
                logger.error(f"降级更新失败: {fallback_e}")

    def _schedule_backtest_redraw(self):
        """Coalesce add_data bursts: one redraw per 100ms max."""
        timer = getattr(self, '_backtest_redraw_timer', None)
        if timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.setInterval(100)
            timer.timeout.connect(self._flush_backtest_redraw)
            self._backtest_redraw_timer = timer
            self._backtest_redraw_count = 0
        self._backtest_redraw_pending = True
        if not timer.isActive():
            timer.start()

    def _flush_backtest_redraw(self):
        if getattr(self, '_backtest_redraw_pending', False):
            self._backtest_redraw_pending = False
            self._backtest_redraw_count = getattr(
                self, '_backtest_redraw_count', 0) + 1
            self._draw_backtest_charts()

    def _draw_backtest_charts(self):
        """绘制回测结果图表（收益率曲线、回撤曲线等）"""
        try:
            if not hasattr(self, '_backtest_metrics') or not self._backtest_metrics:
                return
            
            # 提取数据
            metrics_data = self._backtest_metrics
            
            logger.info(f"_draw_backtest_charts: metrics_data 长度={len(metrics_data) if metrics_data else 0}")
            if metrics_data and len(metrics_data) > 0:
                logger.info(f"前 3 个数据点：{metrics_data[:3]}")
            
            # 提取时间序列数据
            timestamps = []
            cumulative_returns = []
            drawdowns = []
            
            self._backtest_unassessed = 0
            for m in metrics_data:
                if not isinstance(m, dict):
                    self._backtest_unassessed += 1
                    continue
                ts = m.get('timestamp')
                if ts:
                    timestamps.append(ts)
                    _cr = _metric_or_nan(m.get('cumulative_return'))
                    _dd = _metric_or_nan(m.get('current_drawdown'))
                    if _cr != _cr or _dd != _dd:
                        self._backtest_unassessed += 1
                    cumulative_returns.append(_cr)
                    drawdowns.append(_dd)
            
            logger.info(f"提取完成：timestamps={len(timestamps)}, cumulative_returns={len(cumulative_returns)}, drawdowns={len(drawdowns)}")
            if drawdowns:
                logger.info(f"drawdowns 前 5 个值：{drawdowns[:5]}")
            
            if not timestamps:
                return
            
            # 创建 DataFrame 用于绘图
            import pandas as pd
            df = pd.DataFrame({
                'timestamp': timestamps,
                'cumulative_return': cumulative_returns,
                'drawdown': drawdowns
            })
            
            # 直接使用 matplotlib 绘图（不依赖渲染器方法）
            try:
                # 检查是否有 figure 和 axes
                if hasattr(self, 'figure') and hasattr(self, 'price_ax'):
                    # 第一次创建或使用现有坐标轴
                    if not hasattr(self, '_backtest_ax') or self._backtest_ax is None:
                        # 创建新的子图用于回测结果 - 使用单图模式占满整个画布
                        self._backtest_ax = self.figure.add_subplot(111)
                        logger.debug("创建新的回测坐标轴 (单图模式)")
                    
                    # 清除坐标轴上的旧数据（不清除坐标轴本身）
                    self._backtest_ax.clear()
                    
                    # 绘制累计收益率曲线（主坐标轴，蓝色）
                    self._backtest_ax.plot(range(len(df)), df['cumulative_return'], 
                                          'b-', linewidth=2, label='累计收益率')
                    
                    # 绘制回撤曲线（次坐标轴，红色）
                    if hasattr(self, '_backtest_ax2') and self._backtest_ax2:
                        self._backtest_ax2.clear()
                    else:
                        logger.debug("准备创建新的回撤次坐标轴 (twinx)")
                        try:
                            self._backtest_ax2 = self._backtest_ax.twinx()
                            logger.debug(f"成功创建回撤次坐标轴：{self._backtest_ax2}")
                        except Exception as twinx_e:
                            logger.error(f"创建 twinx 失败：{twinx_e}")
                            raise
                    
                    logger.debug(f"开始绘制回撤曲线，数据点数量={len(df)}")
                    if df['drawdown'].notna().any():
                        logger.debug(f"回撤数据范围：min={df['drawdown'].min():.6f}, max={df['drawdown'].max():.6f}")
                    else:
                        logger.warning("回撤数据全部未评估(NaN断线),不画0线")
                    
                    self._backtest_ax2.plot(range(len(df)), df['drawdown'], 
                            'r-', linewidth=1.5, alpha=0.8, label='回撤')
                    self._backtest_ax2.fill_between(range(len(df)), df['drawdown'], 0, 
                                    alpha=0.3, color='red')
                    
                    logger.debug("✅ 回撤曲线绘制完成（红色，填充）")
                    
                    # 设置标题和标签
                    self._backtest_ax.set_title('回测结果', fontsize=12)
                    self._backtest_ax.set_ylabel('累计收益率', fontsize=10, color='blue')
                    self._backtest_ax2.set_ylabel('回撤', fontsize=10, color='red')
                    
                    # 设置坐标轴颜色
                    self._backtest_ax.tick_params(labelcolor='blue')
                    self._backtest_ax2.tick_params(labelcolor='red')
                    
                    # 添加图例
                    self._backtest_ax.legend(loc='upper left', fontsize=9)
                    self._backtest_ax2.legend(loc='upper right', fontsize=9)
                    
                    # 网格
                    self._backtest_ax.grid(True, alpha=0.3)
                    
                    # 刷新画布
                    if hasattr(self, 'canvas'):
                        self.canvas.draw_idle()
                        logger.debug("✅ 画布已刷新")
                    
                    logger.info(f"🎉 回测图表绘制完成，数据点：{len(df)}")
                    
                    # 网格
                    self._backtest_ax.grid(True, alpha=0.3)
                    
                    # 刷新画布
                    if hasattr(self, 'canvas'):
                        self.canvas.draw_idle()
                        logger.debug("✅ 画布已刷新")
                    
                    logger.info(f"🎉 回测综合图表绘制完成，数据点：{len(df)}")
                    
                    # 添加调试日志：检查回撤数据
                    if len(df) > 0:
                        if df['drawdown'].notna().any():
                            logger.debug(f"回撤数据统计：min={df['drawdown'].min():.4f}, max={df['drawdown'].max():.4f}, mean={df['drawdown'].mean():.4f}")
                        if df['drawdown'].notna().any() and df['drawdown'].min() == 0 and df['drawdown'].max() == 0:
                            logger.warning("回撤数据全为 0，可能计算有误")
                else:
                    # 降级：只调用 update
                    self.update()
                    logger.debug("使用通用更新方法")
                    
            except Exception as draw_e:
                logger.error(f"matplotlib绘图失败: {draw_e}")
                # 降级：只调用update
                self.update()
                
        except Exception as e:
            logger.error(f"绘制回测图表失败: {e}")
            # 降级处理
            try:
                self.update()
            except Exception as fallback_e:
                logger.error(f"降级更新失败：{fallback_e}")

    def clear_data(self):
        """清空回测数据"""
        try:
            if hasattr(self, '_backtest_metrics'):
                self._backtest_metrics = []
                logger.debug("已清空回测数据")
            
            # 清除图表上的所有坐标轴
            if hasattr(self, '_backtest_ax') and self._backtest_ax:
                try:
                    self._backtest_ax.clear()
                    logger.debug("已清空回测主坐标轴")
                except Exception as e:
                    logger.warning(f"清空主坐标轴失败：{e}")
            
            if hasattr(self, '_backtest_ax2') and self._backtest_ax2:
                try:
                    self._backtest_ax2.clear()
                    logger.debug("已清空回撤次坐标轴")
                except Exception as e:
                    logger.warning(f"清空回撤坐标轴失败：{e}")
            
            # 刷新画布
            if hasattr(self, 'canvas'):
                self.canvas.draw_idle()
            
            logger.info("回测数据已清空")
            
        except Exception as e:
            logger.error(f"清空数据失败：{e}")

    def _cleanup_resources(self):
        try:
            if hasattr(self, 'event_bus') and self.event_bus:
                self.event_bus.unsubscribe(PatternSignalsDisplayEvent, self._handle_pattern_signals_display)
                if hasattr(self, '_on_tick_event'):
                    from core.events.event_bus import TickDataEvent
                    self.event_bus.unsubscribe(TickDataEvent, self._on_tick_event)
        except Exception as e:
            logger.error(f"取消事件订阅失败: {e}")
        if hasattr(self, 'renderer') and self.renderer:
            # 渲染器为全局单例：只断本实例槽，禁止 blockSignals/disconnect() 毒死其他图表
            for _sig, _slot in (
                ('webgpu_status_changed', '_on_webgpu_status_changed'),
                ('backend_switched', '_on_backend_switched'),
                ('render_progress', '_on_render_progress'),
                ('render_complete', '_on_render_complete'),
                ('render_error', '_on_render_error'),
            ):
                try:
                    sig = getattr(self.renderer, _sig, None)
                    slot = getattr(self, _slot, None)
                    if sig is not None and slot is not None:
                        sig.disconnect(slot)
                except Exception as e:
                    logger.debug(f"断开渲染器信号 {_sig} 失败: {e}")
            if getattr(self, '_pattern_render_timer', None) is not None:
                self._pattern_render_timer.stop()
            self.renderer = None
        if hasattr(self, 'canvas') and self.canvas:
            try:
                self.canvas.close()
            except Exception as e:
                logger.debug(f"关闭canvas失败: {e}")
            self.canvas = None
        if hasattr(self, 'figure'):
            try:
                from matplotlib import pyplot
                pyplot.close(self.figure)
            except Exception as e:
                logger.debug(f"关闭matplotlib图形失败: {e}")
            self.figure = None

    def closeEvent(self, event):
        logger.info("ChartWidget closeEvent 触发")
        self._cleanup_resources()
        super().closeEvent(event)
