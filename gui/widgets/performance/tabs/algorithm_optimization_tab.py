#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
算法优化标签页 - 合并算法性能和自动调优功能
现代化算法优化监控界面，专为量化交易优化
"""

from typing import Dict
import time
import threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from PyQt5.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QFrame, QGridLayout,
    QGroupBox, QPushButton, QProgressBar, QLabel, QTabWidget, QSizePolicy
)
from PyQt5.QtCore import Qt, QTimer
from gui.widgets.performance.components.metric_card import ModernMetricCard
from gui.widgets.performance.components.performance_chart import ModernPerformanceChart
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

# AutoJIT导入（延迟导入以避免循环依赖）
def get_auto_jit_summary():
    try:
        from backtest.auto_jit_decorator import get_auto_jit_summary as _get_auto_jit_summary
        return _get_auto_jit_summary()
    except ImportError:
        return None

def get_auto_jit_functions():
    try:
        from backtest.auto_jit_decorator import get_auto_jit_functions as _get_auto_jit_functions
        return _get_auto_jit_functions()
    except ImportError:
        return None

def get_auto_jit_stats():
    try:
        from backtest.auto_jit_decorator import get_auto_jit_stats as _get_auto_jit_stats
        return _get_auto_jit_stats()
    except ImportError:
        return None

def enable_auto_jit():
    try:
        from backtest.auto_jit_decorator import enable_auto_jit as _enable_auto_jit
        _enable_auto_jit()
        return True
    except ImportError:
        return False

def disable_auto_jit():
    try:
        from backtest.auto_jit_decorator import disable_auto_jit as _disable_auto_jit
        _disable_auto_jit()
        return True
    except ImportError:
        return False

def is_auto_jit_enabled():
    try:
        from backtest.auto_jit_decorator import is_auto_jit_enabled as _is_auto_jit_enabled
        return _is_auto_jit_enabled()
    except ImportError:
        return False


def _jit_count(value, hi=10000000):
    """计数校验(iter221B):非负整数有界,缺失/bool/NaN/9999类域外=None。"""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 0 <= value <= hi else None


def _jit_num(value, lo, hi):
    """数值校验:有限且在域内才返 float,否则 None(显--不直显)。"""
    import math as _m
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    _v = float(value)
    return _v if _m.isfinite(_v) and lo <= _v <= hi else None


class ModernAlgorithmOptimizationTab(QWidget):
    """现代化算法优化标签页 - 合并算法性能和自动调优"""

    def __init__(self):
        super().__init__()
        self.optimization_progress = 0

        # JIT性能监控相关属性
        self.jit_compile_count = 0
        self.jit_compile_time = 0.0
        self.jit_performance_boost = 0.0
        self.active_threads = 0
        self.jit_enabled = True  # JIT优化启用状态

        # 异步数据收集和模块缓存
        self.executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="AlgorithmMonitor")
        self._module_cache = {}  # 缓存导入的模块
        self.jit_monitoring_timer = QTimer(self)
        self.jit_monitoring_timer.timeout.connect(self._collect_jit_data_async)

        # 延迟导入并初始化主题管理器
        _import_theme_manager()
        self.theme_manager = None
        if THEME_MANAGER_AVAILABLE:
            try:
                self.theme_manager = get_theme_manager()
                self.theme_manager.theme_changed.connect(self._on_theme_changed)
            except Exception as e:
                logger.warning(f"获取ThemeManager失败: {e}")

        self.init_ui()

        # 不在初始化时启动定时器，延迟到UI完全准备好后再启动
        # self.jit_monitoring_timer.start(2000)  # 每2秒更新一次

    def init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(5, 5, 5, 5)
        layout.setSpacing(5)

        # 创建子标签页
        self.tab_widget = QTabWidget()

        # 算法性能子标签页
        self.performance_tab = self._create_performance_tab()
        self.tab_widget.addTab(self.performance_tab, "算法性能")

        # JIT性能监控子标签页
        self.jit_tab = self._create_jit_performance_tab()
        self.tab_widget.addTab(self.jit_tab, "JIT性能监控")

        # 自动调优子标签页
        self.tuning_tab = self._create_tuning_tab()
        self.tab_widget.addTab(self.tuning_tab, "自动调优")

        # 性能基准子标签页
        self.benchmark_tab = self._create_benchmark_tab()
        self.tab_widget.addTab(self.benchmark_tab, "性能基准")

        layout.addWidget(self.tab_widget)

    def _create_performance_tab(self):
        """创建算法性能子标签页"""
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(5, 5, 5, 5)
        layout.setSpacing(2)

        # 算法性能指标卡片
        cards_frame = QFrame()
        cards_frame.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        cards_layout = QGridLayout(cards_frame)
        cards_layout.setContentsMargins(2, 2, 2, 2)
        cards_layout.setSpacing(2)

        self.performance_cards = {}
        performance_metrics = [
            ("执行时间", "#3498db", 0, 0),
            ("计算准确率", "#27ae60", 0, 1),
            ("内存效率", "#f39c12", 0, 2),
            ("并发度", "#9b59b6", 0, 3),
            ("错误率", "#e74c3c", 0, 4),
            ("吞吐量", "#1abc9c", 0, 5),
            ("缓存效率", "#e67e22", 0, 6),
            ("算法复杂度", "#95a5a6", 0, 7),
        ]

        for name, color, row, col in performance_metrics:
            unit = "ms" if "时间" in name else "%" if "率" in name or "效率" in name else "ops/s" if "吞吐量" in name else ""
            card = ModernMetricCard(name, "0", unit, color)
            self.performance_cards[name] = card
            cards_layout.addWidget(card, row, col)

        layout.addWidget(cards_frame)

        # 算法性能趋势图
        self.performance_chart = ModernPerformanceChart("算法性能趋势", "line")
        self.performance_chart.setMinimumHeight(200)  # 减少最小高度，更灵活
        layout.addWidget(self.performance_chart, 1)

        return tab

    def _create_jit_performance_tab(self):
        """创建JIT性能监控子标签页"""
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(5, 5, 5, 5)
        layout.setSpacing(5)

        cards_frame = QFrame()
        cards_frame.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        cards_layout = QGridLayout(cards_frame)
        cards_layout.setContentsMargins(2, 2, 2, 2)
        cards_layout.setSpacing(2)

        self.jit_cards = {}
        jit_metrics = [
            ("JIT编译次数", "#3498db", 0, 0),
            ("编译总时间", "#e74c3c", 0, 1),
            ("性能提升", "#27ae60", 0, 2),
            ("活跃线程", "#f39c12", 0, 3),
            ("编译状态", "#9b59b6", 0, 4),
            ("缓存命中", "#1abc9c", 0, 5),
            ("优化等级", "#e67e22", 0, 6),
            ("执行效率", "#95a5a6", 0, 7),
            ("JIT函数数", "#8e44ad", 1, 0),
            ("JIT调用次数", "#17a2b8", 1, 1),
            ("AutoJIT函数数", "#9b59b6", 1, 2),
            ("AutoJIT总调用", "#3498db", 1, 3),
            ("AutoJIT调用", "#27ae60", 1, 4),
            ("原始调用", "#e74c3c", 1, 5),
            ("AutoJIT使用率", "#f39c12", 1, 6),
            ("AutoJIT状态", "#1abc9c", 1, 7),
        ]

        for name, color, row, col in jit_metrics:
            if "时间" in name:
                unit = "ms"
            elif "提升" in name or "命中" in name or "效率" in name or "使用率" in name:
                unit = "%"
            elif "次数" in name or "线程" in name or "等级" in name or "调用" in name:
                unit = ""
            else:
                unit = ""

            card = ModernMetricCard(name, "0", unit, color)
            self.jit_cards[name] = card
            cards_layout.addWidget(card, row, col)

        layout.addWidget(cards_frame)

        # JIT控制面板
        control_group = QGroupBox("JIT编译控制")
        control_layout = QHBoxLayout(control_group)

        self.jit_enable_btn = QPushButton("禁用JIT优化")
        self.jit_enable_btn.setStyleSheet("QPushButton { background-color: #dc3545; color: white; font-weight: bold; }")

        self.jit_enable_btn.clicked.connect(self._toggle_jit_optimization)
        control_layout.addWidget(self.jit_enable_btn)

        self.jit_clear_cache_btn = QPushButton("清理JIT缓存")
        self.jit_clear_cache_btn.clicked.connect(self._clear_jit_cache)
        control_layout.addWidget(self.jit_clear_cache_btn)

        self.autojit_enable_btn = QPushButton("禁用AutoJIT")
        self.autojit_enable_btn.setStyleSheet("QPushButton { background-color: #dc3545; color: white; font-weight: bold; }")
        self.autojit_enable_btn.clicked.connect(self._toggle_autojit_optimization)
        control_layout.addWidget(self.autojit_enable_btn)

        control_layout.addStretch()
        layout.addWidget(control_group)

        # JIT性能趋势图
        self.jit_chart = ModernPerformanceChart("JIT编译性能趋势", "line")
        self.jit_chart.setMinimumHeight(200)  # 减少最小高度，更灵活
        layout.addWidget(self.jit_chart, 1)
        return tab

    def _create_tuning_tab(self):
        """创建自动调优子标签页"""
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(5, 5, 5, 5)
        layout.setSpacing(5)

        # 调优控制面板
        control_group = QGroupBox("调优控制")
        control_layout = QHBoxLayout()

        self.start_tuning_btn = QPushButton("开始调优")
        self.start_tuning_btn.setStyleSheet("QPushButton { background-color: #28a745; color: white; font-weight: bold; }")

        self.start_tuning_btn.clicked.connect(self.start_optimization)
        control_layout.addWidget(self.start_tuning_btn)

        self.stop_tuning_btn = QPushButton("停止调优")
        self.stop_tuning_btn.clicked.connect(self.stop_optimization)
        self.stop_tuning_btn.setEnabled(False)
        control_layout.addWidget(self.stop_tuning_btn)

        control_layout.addStretch()

        # 调优进度
        self.progress_label = QLabel("调优进度: 0%")
        control_layout.addWidget(self.progress_label)

        self.progress_bar = QProgressBar()
        self.progress_bar.setMaximum(100)
        control_layout.addWidget(self.progress_bar)

        control_group.setLayout(control_layout)
        layout.addWidget(control_group)

        # 调优指标卡片 - 一行显示
        cards_frame = QFrame()
        cards_frame.setMinimumHeight(50)  # 减少最小高度，更灵活
        cards_layout = QGridLayout(cards_frame)
        cards_layout.setContentsMargins(2, 2, 2, 2)
        cards_layout.setSpacing(2)

        self.tuning_cards = {}
        tuning_metrics = [
            ("调优进度", "#3498db", 0, 0),
            ("性能提升", "#27ae60", 0, 1),
            ("参数空间", "#f39c12", 0, 2),
            ("收敛速度", "#9b59b6", 0, 3),
            ("最优解质量", "#1abc9c", 0, 4),
            ("迭代次数", "#e67e22", 0, 5),
            ("稳定性", "#2ecc71", 0, 6),
            ("调优效率", "#e74c3c", 0, 7),
        ]

        for name, color, row, col in tuning_metrics:
            unit = "%" if name in ["调优进度", "性能提升", "稳定性", "调优效率"] else "次" if "次数" in name else ""
            card = ModernMetricCard(name, "0", unit, color)
            self.tuning_cards[name] = card
            cards_layout.addWidget(card, row, col)

        layout.addWidget(cards_frame)

        # 调优历史图表
        self.tuning_chart = ModernPerformanceChart("调优历史", "line")
        self.tuning_chart.setMinimumHeight(200)  # 减少最小高度，更灵活
        layout.addWidget(self.tuning_chart, 1)

        return tab

    def _create_benchmark_tab(self):
        """创建性能基准子标签页"""
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(5, 5, 5, 5)
        layout.setSpacing(5)

        # 基准对比指标
        benchmark_group = QGroupBox("性能基准对比")
        benchmark_layout = QGridLayout()

        self.benchmark_cards = {}
        benchmark_metrics = [
            ("当前性能", "#3498db", 0, 0),
            ("基准性能", "#95a5a6", 0, 1),
            ("性能比率", "#27ae60", 0, 2),
            ("排名百分位", "#f39c12", 0, 3),
            ("改进空间", "#e67e22", 0, 4),
            ("稳定性评分", "#9b59b6", 0, 5),
            ("效率评级", "#1abc9c", 0, 6),
            ("综合评分", "#2ecc71", 0, 7),
        ]

        for name, color, row, col in benchmark_metrics:
            unit = "%" if "比率" in name or "百分位" in name or "空间" in name else "分" if "评分" in name or "评级" in name else ""
            card = ModernMetricCard(name, "0", unit, color)
            self.benchmark_cards[name] = card
            benchmark_layout.addWidget(card, row, col)

        benchmark_group.setLayout(benchmark_layout)
        layout.addWidget(benchmark_group)

        # 基准对比图表
        self.benchmark_chart = ModernPerformanceChart("性能基准对比", "bar")
        self.benchmark_chart.setMinimumHeight(250)
        layout.addWidget(self.benchmark_chart, 1)

        return tab

    def update_performance_data(self, performance_metrics: Dict[str, float]):
        """更新算法性能数据"""
        try:
            # 使用 QTimer.singleShot 确保在主线程中更新UI
            from PyQt5.QtCore import QTimer
            QTimer.singleShot(0, self, lambda: self._update_performance_ui_in_main_thread(performance_metrics))

        except Exception as e:
            logger.error(f"更新算法性能数据失败: {e}")

    def _update_performance_ui_in_main_thread(self, performance_metrics: Dict[str, float]):
        """在主线程中更新性能UI"""
        try:
            for name, value in performance_metrics.items():
                if name in self.performance_cards:
                    if value is None or value == 0:
                        self.performance_cards[name].update_value("暂无数据", "neutral")
                    else:
                        # 根据指标类型判断趋势
                        if name in ["计算准确率", "内存效率", "并发度", "吞吐量", "缓存效率"]:
                            trend = "up" if value > 80 else "neutral" if value > 50 else "down"
                        else:  # 执行时间、错误率等，越低越好
                            trend = "down" if value > 80 else "neutral" if value > 50 else "up"

                        self.performance_cards[name].update_value(f"{value:.1f}", trend)

            # 更新图表
            for name, value in performance_metrics.items():
                if name in ["执行时间", "计算准确率", "吞吐量"] and value is not None and value > 0:
                    self.performance_chart.add_data_point(name, value)

        except Exception as e:
            logger.error(f"在主线程中更新性能UI失败: {e}")

    def update_tuning_data(self, tuning_metrics: Dict[str, float]):
        """更新自动调优数据"""
        try:
            # 使用 QTimer.singleShot 确保在主线程中更新UI
            from PyQt5.QtCore import QTimer
            QTimer.singleShot(0, self, lambda: self._update_tuning_ui_in_main_thread(tuning_metrics))

        except Exception as e:
            logger.error(f"更新自动调优数据失败: {e}")

    def _update_tuning_ui_in_main_thread(self, tuning_metrics: Dict[str, float]):
        """在主线程中更新调优UI"""
        try:
            for name, value in tuning_metrics.items():
                if name in self.tuning_cards:
                    if value is None or value == 0:
                        self.tuning_cards[name].update_value("暂无数据", "neutral")
                    else:
                        # 大部分调优指标，数值越高越好
                        trend = "up" if value > 70 else "neutral" if value > 40 else "down"

                        if name == "迭代次数":
                            self.tuning_cards[name].update_value(f"{int(value)}", trend)
                        else:
                            self.tuning_cards[name].update_value(f"{value:.1f}", trend)

            # 更新进度
            progress = tuning_metrics.get("调优进度")
            self.optimization_progress = progress
            if progress is None:
                self.progress_bar.setValue(0)
                self.progress_label.setText("调优进度: 未接入")
            else:
                self.progress_bar.setValue(int(progress))
                self.progress_label.setText(f"调优进度: {progress:.1f}%")

            # 更新图表
            for name, value in tuning_metrics.items():
                if name in ["调优进度", "性能提升", "收敛速度"] and value is not None and value > 0:
                    self.tuning_chart.add_data_point(name, value)

        except Exception as e:
            logger.error(f"在主线程中更新调优UI失败: {e}")

    def update_benchmark_data(self, benchmark_metrics: Dict[str, float]):
        """更新性能基准数据"""
        try:
            # 使用 QTimer.singleShot 确保在主线程中更新UI
            from PyQt5.QtCore import QTimer
            QTimer.singleShot(0, self, lambda: self._update_benchmark_ui_in_main_thread(benchmark_metrics))

        except Exception as e:
            logger.error(f"更新性能基准数据失败: {e}")

    def _update_benchmark_ui_in_main_thread(self, benchmark_metrics: Dict[str, float]):
        """在主线程中更新基准UI"""
        try:
            for name, value in benchmark_metrics.items():
                if name in self.benchmark_cards:
                    if value is None or value == 0:
                        self.benchmark_cards[name].update_value("暂无数据", "neutral")
                    else:
                        # 根据指标类型判断趋势
                        if name in ["性能比率", "排名百分位", "稳定性评分", "效率评级", "综合评分"]:
                            trend = "up" if value > 80 else "neutral" if value > 60 else "down"
                        else:
                            trend = "neutral"

                        self.benchmark_cards[name].update_value(f"{value:.1f}", trend)

            # 更新基准对比图表
            chart_data = {
                "当前性能": benchmark_metrics.get("当前性能"),
                "基准性能": benchmark_metrics.get("基准性能"),
            }
            for name, value in chart_data.items():
                if value is not None and value > 0:
                    self.benchmark_chart.add_data_point(name, value)

        except Exception as e:
            logger.error(f"在主线程中更新基准UI失败: {e}")

    def start_optimization(self):
        """开始自动调优 (R6: 未接入真实调优服务时如实提示,不假运行)"""
        try:
            from PyQt5.QtWidgets import QMessageBox
            QMessageBox.warning(self, "未接入", "算法自动调优服务未接入，未启动任何调优任务。")
            self.start_tuning_btn.setEnabled(True)
            self.stop_tuning_btn.setEnabled(False)
        except Exception as e:
            logger.error(f"启动自动调优失败: {e}")

    def stop_optimization(self):
        """停止自动调优"""
        try:
            self.start_tuning_btn.setEnabled(True)
            self.stop_tuning_btn.setEnabled(False)
            logger.info("停止算法自动调优")

        except Exception as e:
            logger.error(f"停止自动调优失败: {e}")

    def update_data(self, data: Dict[str, any]):
        """统一数据更新接口"""
        try:
            # 根据数据类型分发到不同的更新方法
            if 'performance_metrics' in data:
                self.update_performance_data(data['performance_metrics'])

            if 'tuning_metrics' in data:
                self.update_tuning_data(data['tuning_metrics'])

            if 'benchmark_metrics' in data:
                self.update_benchmark_data(data['benchmark_metrics'])

        except Exception as e:
            logger.error(f"更新算法优化数据失败: {e}")

    def _get_cached_module(self, module_name):
        """获取缓存的模块，避免重复导入"""
        if module_name not in self._module_cache:
            try:
                if module_name == "backtest.jit_optimizer":
                    from backtest.jit_optimizer import jit_optimizer
                    self._module_cache[module_name] = jit_optimizer
                else:
                    self._module_cache[module_name] = None
            except ImportError:
                self._module_cache[module_name] = None
        return self._module_cache[module_name]

    def _collect_jit_data_async(self):
        """异步收集JIT数据，避免UI卡死"""
        try:
            # 检查线程池是否已关闭
            if self.executor is None or self.executor._shutdown:
                return
            # 提交后台任务
            future = self.executor.submit(self._collect_jit_data)
            # 设置回调，在主线程中更新UI
            future.add_done_callback(lambda f, _cb=self._on_jit_data_collected: __import__('PyQt5.QtCore', fromlist=['QTimer']).QTimer.singleShot(0, self, lambda: _cb(f)))  # R3 worker->UI thread
        except RuntimeError as e:
            if "shutdown" in str(e):
                logger.debug("线程池已关闭，跳过JIT数据收集")
            else:
                logger.error(f"提交异步JIT数据收集任务失败: {e}")
        except Exception as e:
            logger.error(f"提交异步JIT数据收集任务失败: {e}")

    def _collect_jit_data(self):
        """在后台线程中收集JIT数据"""
        try:
            data = {}

            # 获取活跃线程数（快速操作）
            data['active_threads'] = threading.active_count()

            # 尝试获取JIT优化器数据
            jit_optimizer = self._get_cached_module("backtest.jit_optimizer")
            if jit_optimizer and hasattr(jit_optimizer, 'get_stats'):
                try:
                    jit_stats = jit_optimizer.get_stats()
                    data['jit_stats'] = jit_stats
                    data['jit_available'] = True

                    # 获取其他JIT相关数据
                    if hasattr(jit_optimizer, 'get_cache_stats'):
                        data['cache_stats'] = jit_optimizer.get_cache_stats()
                    if hasattr(jit_optimizer, 'get_optimization_level'):
                        data['optimization_level'] = jit_optimizer.get_optimization_level()
                    if hasattr(jit_optimizer, 'get_execution_efficiency'):
                        data['execution_efficiency'] = jit_optimizer.get_execution_efficiency()
                    if hasattr(jit_optimizer, 'get_jit_usage'):
                        data['jit_usage'] = jit_optimizer.get_jit_usage()

                except Exception as e:
                    logger.warning(f"获取JIT统计失败: {e}")
                    data['jit_available'] = False
            else:
                data['jit_available'] = False

            # 尝试获取AutoJIT数据
            autojit_summary = get_auto_jit_summary()
            if autojit_summary:
                data['autojit_available'] = True
                data['autojit_summary'] = autojit_summary
                data['autojit_functions'] = get_auto_jit_functions()
                data['autojit_stats'] = get_auto_jit_stats()
                data['autojit_enabled'] = is_auto_jit_enabled()
            else:
                data['autojit_available'] = False

            return data

        except Exception as e:
            logger.error(f"后台JIT数据收集失败: {e}")
            return None

    def _on_jit_data_collected(self, future):
        """JIT数据收集完成的回调，在主线程中更新UI"""
        try:
            # 获取结果，设置超时避免阻塞
            data = future.result(timeout=0.5)  # 500ms超时
            if data is None:
                self._show_jit_no_data()
                return

            self._update_jit_stats_with_data(data)

        except TimeoutError:
            logger.warning("JIT数据收集超时")
            self._show_jit_no_data()
        except Exception as e:
            logger.error(f"处理收集的JIT数据失败: {e}")
            self._show_jit_no_data()

    def _update_jit_stats_with_data(self, data):
        """使用收集的数据更新JIT统计(iter221B:strict_bool 解析可用性,
        缺字段/域外/NaN 显--,空统计不显0/空闲冒充实测)。"""
        try:
            if not isinstance(data, dict):
                self._show_jit_no_data(); return
            from core.bool_parsing import strict_bool as _sb221, \
                is_valid_bool_value as _ivb221

            def _card(name, text, trend="neutral"):
                if name in self.jit_cards:
                    self.jit_cards[name].update_value(text, trend)

            _threads = _jit_count(data.get('active_threads'), hi=100000)
            self.active_threads = _threads
            _card("活跃线程", str(_threads) if _threads is not None else "--",
                  "up" if (_threads or 0) > 5 else "neutral")

            _jit_avail = data.get('jit_available')
            if _ivb221(_jit_avail) and _sb221(_jit_avail):
                jit_stats = data.get('jit_stats')
                jit_stats = jit_stats if isinstance(jit_stats, dict) else {}
                _cc = _jit_count(jit_stats.get('compile_count'))
                _ct = _jit_num(jit_stats.get('compile_time'), 0, 86400)
                _boost = _jit_num(jit_stats.get('performance_boost'), -100, 1000)
                self.jit_compile_count = _cc
                self.jit_compile_time = _ct
                self.jit_performance_boost = _boost
                _card("JIT编译次数", str(_cc) if _cc is not None else "--")
                _card("编译总时间", f"{_ct:.1f}" if _ct is not None else "--")
                _card("性能提升", f"{_boost:.1f}" if _boost is not None else "--",
                      "up" if (_boost or 0) > 50 else "neutral")
                _card("编译状态",
                      "--" if _cc is None else ("活跃" if _cc > 0 else "空闲"))
                cache_stats = data.get('cache_stats')
                _hit = (_jit_num(cache_stats.get('hit_rate'), 0, 100)
                        if isinstance(cache_stats, dict) else None)
                _card("缓存命中", f"{_hit:.1f}" if _hit is not None else "--",
                      "up" if (_hit or 0) > 80 else "neutral")
                _opt = _jit_count(data.get('optimization_level'), hi=3)
                _card("优化等级", f"O{_opt}" if _opt is not None else "--")
                _eff = _jit_num(data.get('execution_efficiency'), 0, 100)
                _card("执行效率", f"{_eff:.1f}" if _eff is not None else "--",
                      "up" if (_eff or 0) > 85 else "neutral")
                jit_usage = data.get('jit_usage')
                if isinstance(jit_usage, dict):
                    _funcs = jit_usage.get('functions')
                    _card("JIT函数数",
                          str(len(_funcs)) if isinstance(_funcs, (list, tuple))
                          and len(_funcs) <= 100000 else "--")
                    _tc = _jit_count(jit_usage.get('total_calls'), hi=10**9)
                    _card("JIT调用次数", str(_tc) if _tc is not None else "--",
                          "up" if (_tc or 0) > 100 else "neutral")
                    _mu_name = jit_usage.get('most_used_name')
                    _mu_cnt = _jit_count(jit_usage.get('most_used_count'), hi=10**9)
                    _card("最常用函数",
                          f"{_mu_name}({_mu_cnt})" if isinstance(_mu_name, str)
                          and _mu_name.strip() and _mu_cnt is not None else "--")
                    _lu = jit_usage.get('last_used_name')
                    _card("最近使用",
                          _lu if isinstance(_lu, str) and _lu.strip() else "--")
                else:
                    for _n in ("JIT函数数", "JIT调用次数", "最常用函数", "最近使用"):
                        _card(_n, "--")
                if hasattr(self, 'jit_chart') and None not in (
                        _boost, _ct, _threads):
                    self.jit_chart.add_data_point("性能提升", _boost)
                    self.jit_chart.add_data_point("编译时间", _ct)
                    self.jit_chart.add_data_point("活跃线程", _threads * 10)
            else:
                self.jit_compile_count = None
                self.jit_compile_time = None
                self.jit_performance_boost = None
                for _n in ("JIT编译次数", "编译总时间", "性能提升", "编译状态",
                           "缓存命中", "优化等级", "执行效率", "JIT函数数",
                           "JIT调用次数", "最常用函数", "最近使用"):
                    _card(_n, "--")

            _aj_avail = data.get('autojit_available')
            autojit_summary = data.get('autojit_summary')
            if _ivb221(_aj_avail) and _sb221(_aj_avail) \
                    and isinstance(autojit_summary, dict) and autojit_summary:
                for _card_name, _key in (("AutoJIT函数数", 'total_functions'),
                                         ("AutoJIT总调用", 'total_calls'),
                                         ("AutoJIT调用", 'jit_calls'),
                                         ("原始调用", 'original_calls')):
                    _v = _jit_count(autojit_summary.get(_key), hi=10**9)
                    _card(_card_name, str(_v) if _v is not None else "--")
                _usage = _jit_num(autojit_summary.get('jit_usage_rate'), 0, 100)
                _card("AutoJIT使用率",
                      f"{_usage:.1f}" if _usage is not None else "--",
                      "up" if (_usage or 0) > 80 else "neutral")
                _en = autojit_summary.get('jit_enabled')
                if _ivb221(_en):
                    _enabled = _sb221(_en)
                    _card("AutoJIT状态", "启用" if _enabled else "禁用",
                          "up" if _enabled else "down")
                else:
                    _card("AutoJIT状态", "--")
            else:
                for _n in ("AutoJIT函数数", "AutoJIT总调用", "AutoJIT调用",
                           "原始调用", "AutoJIT使用率", "AutoJIT状态"):
                    _card(_n, "--")
        except Exception as e:
            logger.error(f"更新JIT统计失败: {e}")
            self._show_jit_no_data()

    def _show_jit_no_data(self):
        """显示JIT无数据状态"""
        jit_metrics = ["JIT编译次数", "编译总时间", "性能提升", "编译状态", "缓存命中", "优化等级", "执行效率"]
        for metric_name in jit_metrics:
            if metric_name in self.jit_cards:
                self.jit_cards[metric_name].update_value("--", "neutral")
        if "活跃线程" in self.jit_cards:
            _at = _jit_count(getattr(self, 'active_threads', None), hi=100000)
            self.jit_cards["活跃线程"].update_value(
                str(_at) if _at is not None else "--", "neutral")

    def _toggle_jit_optimization(self):
        """切换JIT优化状态:后端成功后才改UI,失败不假报"""
        try:
            from backtest.jit_optimizer import jit_optimizer
            _target = not self.jit_enabled
            if _target:
                jit_optimizer.enable()
            else:
                jit_optimizer.disable()
            self.jit_enabled = _target
            self.jit_enable_btn.setText("禁用JIT优化" if _target else "启用JIT优化")
            self.jit_enable_btn.setStyleSheet(
                "QPushButton { background-color: #dc3545; color: white; font-weight: bold; }"
                if _target else
                "QPushButton { background-color: #28a745; color: white; font-weight: bold; }")
            logger.info(f"JIT优化已{'启用' if _target else '禁用'}")
        except Exception as e:
            logger.error(f"切换JIT优化状态失败(UI未改): {e}")

    def _clear_jit_cache(self):
        """清理JIT缓存"""
        try:
            # 重置JIT统计
            self.jit_compile_count = 0
            self.jit_compile_time = 0.0
            self.jit_performance_boost = 0.0

            from backtest.jit_optimizer import jit_optimizer
            jit_optimizer.clear_cache()
            logger.info("JIT缓存已清理")
        except Exception as e:
            logger.error(f"清理JIT缓存失败: {e}")

    def _toggle_autojit_optimization(self):
        """切换AutoJIT优化状态"""
        try:
            current_text = self.autojit_enable_btn.text()
            if "启用" in current_text:
                if enable_auto_jit():
                    self.autojit_enable_btn.setText("禁用AutoJIT")
                    self.autojit_enable_btn.setStyleSheet("QPushButton { background-color: #dc3545; color: white; font-weight: bold; }")
                    logger.info("AutoJIT已成功启用")
                else:
                    logger.warning("AutoJIT启用失败(UI未改)")
            else:
                if disable_auto_jit():
                    self.autojit_enable_btn.setText("启用AutoJIT")
                    self.autojit_enable_btn.setStyleSheet("QPushButton { background-color: #28a745; color: white; font-weight: bold; }")
                    logger.info("AutoJIT已成功禁用")
                else:
                    logger.warning("AutoJIT禁用失败(UI未改)")
        except Exception as e:
            logger.error(f"切换AutoJIT优化状态失败: {e}")

    def _on_theme_changed(self):
        """主题变化回调"""
        try:
            # 更新所有卡片的主题样式
            if hasattr(self, 'cards'):
                for card in self.cards.values():
                    if hasattr(card, 'update_theme'):
                        card.update_theme()
            
            # 更新图表主题
            if hasattr(self, 'performance_chart') and hasattr(self.performance_chart, 'update_theme'):
                self.performance_chart.update_theme()
                
            logger.debug("算法优化标签页主题已更新")
        except Exception as e:
            logger.error(f"更新算法优化标签页主题失败: {e}")

    def cleanup(self):
        """清理资源 - 优化性能，避免卡顿"""
        try:
            logger.info("开始清理 ModernAlgorithmOptimizationTab 资源...")

            # 停止JIT监控定时器
            if hasattr(self, 'jit_monitoring_timer') and self.jit_monitoring_timer:
                try:
                    self.jit_monitoring_timer.stop()
                    logger.debug("JIT监控定时器已停止")
                except Exception as e:
                    logger.debug(f"停止JIT监控定时器失败: {e}")

            # 关闭线程池 - 使用非阻塞关闭
            if hasattr(self, 'executor') and self.executor:
                try:
                    self.executor.shutdown(wait=False, cancel_futures=True)
                    logger.debug("算法优化监控线程池已请求关闭(在跑任务未确认)")
                except Exception as e:
                    logger.debug(f"关闭线程池失败: {e}")

            # 清理模块缓存
            if hasattr(self, '_module_cache'):
                self._module_cache.clear()
                logger.debug("模块缓存已清理")

            logger.info("ModernAlgorithmOptimizationTab 资源清理完成")
        except Exception as e:
            logger.error(f"清理算法优化资源失败: {e}")

    def resizeEvent(self, event):
        """窗口大小改变事件处理"""
        super().resizeEvent(event)
        self._update_responsive_layout()

    def _update_responsive_layout(self):
        """更新响应式布局"""
        try:
            window_width = self.width()
            window_height = self.height()

            logger.debug(f"AlgorithmOptimizationTab 响应式布局更新: {window_width}x{window_height}")

            # 更新算法性能卡片高度
            cards_frames = self.findChildren(QFrame)
            for frame in cards_frames:
                if frame.layout() and isinstance(frame.layout(), QGridLayout):
                    frame_height = max(80, int(window_height * 0.15))
                    frame.setMinimumHeight(frame_height)
                    frame.setMaximumHeight(int(window_height * 0.2))

            # 更新性能图表高度
            if hasattr(self, 'performance_chart'):
                chart_height = max(150, int(window_height * 0.3))
                self.performance_chart.setMinimumHeight(chart_height)

            # 更新JIT图表高度
            if hasattr(self, 'jit_chart'):
                chart_height = max(150, int(window_height * 0.3))
                self.jit_chart.setMinimumHeight(chart_height)

        except Exception as e:
            logger.error(f"更新响应式布局失败: {e}")
