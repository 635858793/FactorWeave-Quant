#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
多智能体状态监控面板
监控各Agent的运行状态和性能
"""

import sys
import os
from datetime import datetime, timedelta
from typing import Dict, Any, List, Optional, Tuple
from PyQt5.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, 
    QFrame, QTabWidget, QScrollArea, QGroupBox, QGridLayout,
    QTableWidget, QTableWidgetItem, QProgressBar, QSlider, QComboBox,
    QCheckBox, QListWidget, QListWidgetItem, QSizePolicy, QSplitter
)
from PyQt5.QtCore import Qt, QTimer, pyqtSignal, QSize
from PyQt5.QtGui import QFont, QColor, QPixmap, QPainter, QBrush, QPen

from loguru import logger

try:
    import matplotlib.pyplot as plt
    from matplotlib.backends.backend_qt5agg import FigureCanvasQTAgg as FigureCanvas
    from matplotlib.figure import Figure
    import matplotlib.dates as mdates
    CHARTS_AVAILABLE = True
except ImportError:
    logger.info("matplotlib 未安装，图表功能将受限")
    CHARTS_AVAILABLE = False

from core.services.bettafish_monitoring_service import BettaFishMonitoringService


_META_KEYS = ('performance_history', 'resource_history', 'logs')
# 指标量纲:百分比0..100,其余非负有限;bool/NaN/inf/负值一律未评估
_METRIC_RANGES = {
    'cpu_usage': (0.0, 100.0), 'error_rate': (0.0, 100.0),
    'success_rate': (0.0, 100.0), 'performance_score': (0.0, 100.0),
}

def _valid_metric(v, lo=0.0, hi=None):
    import math as _m
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not _m.isfinite(v):
        return None
    _f = float(v)
    if _f < lo or (hi is not None and _f > hi):
        return None
    return _f

def _fmt_metric(v, fmt, suffix='', lo=0.0, hi=None):
    """缺失/非有限/越界显--不假0。"""
    _f = _valid_metric(v, lo, hi)
    return '--' if _f is None else format(_f, fmt) + suffix

def _fmt_key(data, key, fmt, suffix=''):
    _lo, _hi = _METRIC_RANGES.get(key, (0.0, None))
    return _fmt_metric(data.get(key) if isinstance(data, dict) else None,
                       fmt, suffix, _lo, _hi)


class MultiAgentStatusPanel(QWidget):
    """
    多智能体状态监控面板
    
    提供多智能体系统各Agent的运行状态监控：
    - Agent状态总览
    - Agent性能指标
    - 资源使用情况
    - Agent日志和错误
    """

    # 信号定义
    agent_alert = pyqtSignal(str, str)  # Agent告警信号(级别, 消息)
    agent_update = pyqtSignal(dict)  # Agent更新信号

    def __init__(self, parent=None, monitoring_service: BettaFishMonitoringService = None):
        """
        初始化多智能体状态监控面板

        Args:
            parent: 父组件
            monitoring_service: BettaFish监控服务实例
        """
        super().__init__(parent)
        
        # 初始化组件
        self._monitoring_service = monitoring_service
        
        # Agent数据
        self._agents_data = {}
        self._meta_data = {}  # performance/resource/logs 与 Agent 行分开存
        self._logs_cleared_watermark = None  # 清除水位:<=此时间的日志刷新不复活
        self._logs_truncated_count = 0
        self._data_stale = True
        self._last_refresh_error = None
        
        # 定时器用于刷新Agent数据
        self._update_timer = QTimer(self)
        self._update_timer.timeout.connect(self._update_agents_data)
        
        # 初始化UI
        self._init_ui()
        
        # 启动定时器
        self._update_timer.start(10000)  # 每10秒更新一次

    def _init_ui(self):
        """初始化UI"""
        # 设置主布局
        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(5, 5, 5, 5)
        main_layout.setSpacing(5)
        
        # 创建控制面板
        self._create_control_panel(main_layout)
        
        # 创建Agent状态选项卡
        self._create_agent_status_tabs(main_layout)

    def _create_control_panel(self, layout):
        """创建控制面板"""
        control_frame = QFrame()
        control_frame.setFrameStyle(QFrame.StyledPanel)
        
        control_layout = QHBoxLayout(control_frame)
        
        # Agent过滤
        control_layout.addWidget(QLabel("Agent过滤:"))
        self.agent_filter_combo = QComboBox()
        self.agent_filter_combo.addItems(["全部", "舆情分析", "新闻分析", "技术分析", "风险评估", "融合引擎"])
        self.agent_filter_combo.currentTextChanged.connect(self._filter_agents)
        control_layout.addWidget(self.agent_filter_combo)
        
        # 实时更新开关
        self.realtime_update_check = QCheckBox("实时更新")
        self.realtime_update_check.setChecked(True)
        self.realtime_update_check.toggled.connect(self._toggle_realtime_update)
        control_layout.addWidget(self.realtime_update_check)
        
        # 刷新按钮
        refresh_btn = QPushButton("刷新")
        refresh_btn.clicked.connect(self._update_agents_data)
        control_layout.addWidget(refresh_btn)
        
        layout.addWidget(control_frame)

    def _create_agent_status_tabs(self, layout):
        """创建Agent状态选项卡"""
        # 创建选项卡容器
        self.agent_tab_widget = QTabWidget()
        
        # 创建各个选项卡
        self._create_agent_overview_tab()
        self._create_agent_performance_tab()
        self._create_resource_usage_tab()
        self._create_agent_logs_tab()
        
        layout.addWidget(self.agent_tab_widget)

    def _create_agent_overview_tab(self):
        """创建Agent概览选项卡"""
        overview_widget = QWidget()
        overview_layout = QVBoxLayout(overview_widget)
        
        # Agent状态表格
        self.agent_status_table = QTableWidget()
        self.agent_status_table.setColumnCount(7)
        self.agent_status_table.setHorizontalHeaderLabels([
            "Agent名称", "状态", "CPU使用率", "内存使用", "响应时间", "错误率", "最后更新"
        ])
        self.agent_status_table.setAlternatingRowColors(True)
        self.agent_status_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.agent_status_table.setEditTriggers(QTableWidget.NoEditTriggers)
        overview_layout.addWidget(self.agent_status_table)
        
        # 系统总览
        system_overview_group = QGroupBox("系统总览")
        system_overview_layout = QGridLayout(system_overview_group)
        
        # 系统指标
        self.system_metrics = {
            'total_agents': QLabel("未接入"),
            'running_agents': QLabel("未接入"),
            'total_cpu_usage': QLabel("未接入"),
            'total_memory_usage': QLabel("未接入"),
            'avg_response_time': QLabel("未接入"),
            'overall_error_rate': QLabel("未接入")
        }
        
        # 添加系统指标标签
        system_overview_layout.addWidget(QLabel("Agent总数:"), 0, 0)
        system_overview_layout.addWidget(self.system_metrics['total_agents'], 0, 1)
        
        system_overview_layout.addWidget(QLabel("运行中Agent:"), 0, 2)
        system_overview_layout.addWidget(self.system_metrics['running_agents'], 0, 3)
        
        system_overview_layout.addWidget(QLabel("CPU总使用率:"), 1, 0)
        system_overview_layout.addWidget(self.system_metrics['total_cpu_usage'], 1, 1)
        
        system_overview_layout.addWidget(QLabel("内存总使用:"), 1, 2)
        system_overview_layout.addWidget(self.system_metrics['total_memory_usage'], 1, 3)
        
        system_overview_layout.addWidget(QLabel("平均响应时间:"), 2, 0)
        system_overview_layout.addWidget(self.system_metrics['avg_response_time'], 2, 1)
        
        system_overview_layout.addWidget(QLabel("总体错误率:"), 2, 2)
        system_overview_layout.addWidget(self.system_metrics['overall_error_rate'], 2, 3)
        
        overview_layout.addWidget(system_overview_group)
        
        # 添加到选项卡
        self.agent_tab_widget.addTab(overview_widget, "Agent概览")

    def _create_agent_performance_tab(self):
        """创建Agent性能选项卡"""
        performance_widget = QWidget()
        performance_layout = QVBoxLayout(performance_widget)
        
        # Agent性能图表
        if CHARTS_AVAILABLE:
            self._create_performance_chart(performance_layout)
        else:
            placeholder_label = QLabel("图表功能需要安装matplotlib库")
            placeholder_label.setAlignment(Qt.AlignCenter)
            performance_layout.addWidget(placeholder_label)
        
        # Agent性能表格
        self.agent_performance_table = QTableWidget()
        self.agent_performance_table.setColumnCount(6)
        self.agent_performance_table.setHorizontalHeaderLabels([
            "Agent名称", "响应时间", "吞吐量", "成功率", "错误数", "评分"
        ])
        self.agent_performance_table.setAlternatingRowColors(True)
        self.agent_performance_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.agent_performance_table.setEditTriggers(QTableWidget.NoEditTriggers)
        performance_layout.addWidget(self.agent_performance_table)
        
        # 添加到选项卡
        self.agent_tab_widget.addTab(performance_widget, "性能监控")

    def _create_resource_usage_tab(self):
        """创建资源使用选项卡"""
        resource_widget = QWidget()
        resource_layout = QVBoxLayout(resource_widget)
        
        # 资源使用图表
        if CHARTS_AVAILABLE:
            self._create_resource_chart(resource_layout)
        else:
            placeholder_label = QLabel("图表功能需要安装matplotlib库")
            placeholder_label.setAlignment(Qt.AlignCenter)
            resource_layout.addWidget(placeholder_label)
        
        # 资源使用详情表格
        self.resource_usage_table = QTableWidget()
        self.resource_usage_table.setColumnCount(6)
        self.resource_usage_table.setHorizontalHeaderLabels([
            "Agent名称", "CPU使用率", "内存使用", "磁盘I/O", "网络I/O", "负载指数"
        ])
        self.resource_usage_table.setAlternatingRowColors(True)
        self.resource_usage_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.resource_usage_table.setEditTriggers(QTableWidget.NoEditTriggers)
        resource_layout.addWidget(self.resource_usage_table)
        
        # 添加到选项卡
        self.agent_tab_widget.addTab(resource_widget, "资源使用")

    def _create_agent_logs_tab(self):
        """创建Agent日志选项卡"""
        logs_widget = QWidget()
        logs_layout = QVBoxLayout(logs_widget)
        
        # 日志过滤器
        log_filter_frame = QFrame()
        log_filter_layout = QHBoxLayout(log_filter_frame)
        
        log_filter_layout.addWidget(QLabel("日志级别:"))
        self.log_level_combo = QComboBox()
        self.log_level_combo.addItems(["全部", "DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"])
        self.log_level_combo.currentTextChanged.connect(self._filter_logs)
        log_filter_layout.addWidget(self.log_level_combo)
        
        log_filter_layout.addWidget(QLabel("Agent过滤:"))
        self.log_agent_combo = QComboBox()
        self.log_agent_combo.addItems(["全部", "舆情分析", "新闻分析", "技术分析", "风险评估", "融合引擎"])
        self.log_agent_combo.currentTextChanged.connect(self._filter_logs)
        log_filter_layout.addWidget(self.log_agent_combo)
        
        log_filter_layout.addWidget(QLabel("时间范围:"))
        self.log_time_combo = QComboBox()
        self.log_time_combo.addItems(["全部", "最近1小时", "最近6小时", "最近24小时"])
        self.log_time_combo.currentTextChanged.connect(self._filter_logs)
        log_filter_layout.addWidget(self.log_time_combo)
        
        log_filter_layout.addStretch()
        
        # 清除日志按钮
        clear_logs_btn = QPushButton("清除日志")
        clear_logs_btn.clicked.connect(self._clear_logs)
        log_filter_layout.addWidget(clear_logs_btn)
        
        logs_layout.addWidget(log_filter_frame)
        
        # 日志表格
        self.agent_logs_table = QTableWidget()
        self.agent_logs_table.setColumnCount(5)
        self.agent_logs_table.setHorizontalHeaderLabels([
            "时间", "Agent", "级别", "消息", "异常"
        ])
        self.agent_logs_table.setAlternatingRowColors(True)
        self.agent_logs_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.agent_logs_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.agent_logs_table.setWordWrap(True)
        logs_layout.addWidget(self.agent_logs_table)
        
        # 添加到选项卡
        self.agent_tab_widget.addTab(logs_widget, "日志监控")

    def _create_performance_chart(self, layout):
        """创建性能图表"""
        # 创建图形和画布
        self.performance_figure = Figure(figsize=(5, 3), dpi=100)
        self.performance_canvas = FigureCanvas(self.performance_figure)
        
        # 创建子图
        self.performance_ax = self.performance_figure.add_subplot(111)
        
        # 初始化图表
        self.performance_ax.set_title("Agent性能趋势")
        self.performance_ax.set_ylabel("响应时间(秒)")
        self.performance_ax.set_xlabel("时间")
        
        # 添加到布局
        layout.addWidget(self.performance_canvas)
        
        # 初始化线条
        self.performance_lines = {}
        
        # 为每个Agent创建线条
        for agent_name in self._agents_data.keys():
            self.performance_lines[agent_name], = self.performance_ax.plot(
                [], [], label=self._get_agent_display_name(agent_name)
            )
        
        # 添加图例
        self.performance_ax.legend(loc='upper right')
        
        # 刷新画布
        self.performance_canvas.draw()

    def _create_resource_chart(self, layout):
        """创建资源使用图表"""
        # 创建图形和画布
        self.resource_figure = Figure(figsize=(5, 3), dpi=100)
        self.resource_canvas = FigureCanvas(self.resource_figure)
        
        # 创建子图
        self.resource_ax = self.resource_figure.add_subplot(111)
        
        # 初始化图表
        self.resource_ax.set_title("Agent资源使用")
        self.resource_ax.set_ylabel("使用率(%)")
        self.resource_ax.set_xlabel("时间")
        
        # 添加到布局
        layout.addWidget(self.resource_canvas)
        
        # 初始化线条
        self.resource_lines = {}
        
        # 为每个Agent创建线条
        for agent_name in self._agents_data.keys():
            self.resource_lines[agent_name], = self.resource_ax.plot(
                [], [], label=self._get_agent_display_name(agent_name)
            )
        
        # 添加图例
        self.resource_ax.legend(loc='upper right')
        
        # 刷新画布
        self.resource_canvas.draw()

    def _refresh_all_views(self):
        self._update_agent_status_table()
        self._update_system_metrics()
        self._update_agent_performance_table()
        self._update_resource_usage_table()
        if CHARTS_AVAILABLE:
            self._update_performance_chart()
            self._update_resource_chart()
        self._update_agent_logs()
        self._check_agent_alerts()

    def _update_agents_data(self):
        """更新Agent数据;meta键分开存,异常/无数据清空并标陈旧,不保留旧表冒充新鲜。"""
        try:
            agents_data = None
            if self._monitoring_service and hasattr(self._monitoring_service, 'get_agents_status'):
                agents_data = self._monitoring_service.get_agents_status()
            if not isinstance(agents_data, dict) or not agents_data:
                raise ValueError('no_agents_data')
            self._meta_data = {k: agents_data[k] for k in _META_KEYS if k in agents_data}
            if isinstance(self._meta_data.get('logs'), (list, tuple)):
                self._meta_data['logs'] = self._prepare_logs(self._meta_data['logs'])
            self._agents_data = {k: v for k, v in agents_data.items()
                                 if k not in _META_KEYS and isinstance(v, dict)}
            self._data_stale = False
            self._last_refresh_error = None
            self._refresh_all_views()
            self.agent_update.emit({**self._agents_data, **self._meta_data})
        except Exception as e:
            logger.error(f"更新Agent数据失败: {e}")
            self._agents_data = {}
            self._meta_data = {}
            self._data_stale = True
            self._last_refresh_error = str(e)
            try:
                self._refresh_all_views()  # 清空各表/指标,不挂陈旧值
            except Exception as _e2:
                logger.error(f"清空Agent视图失败: {_e2}")

    def _update_agent_status_table(self):
        """更新Agent状态表格"""
        # 获取当前过滤
        filter_text = self.agent_filter_combo.currentText()
        
        # 设置表格行数
        filtered_agents = self._filter_agents_by_name(filter_text)
        self.agent_status_table.setRowCount(len(filtered_agents))
        
        # 添加数据
        for row, agent_name in enumerate(filtered_agents):
            agent_data = self._agents_data.get(agent_name, {})
            if not isinstance(agent_data, dict): agent_data = {}
            
            # Agent名称
            name_item = QTableWidgetItem(self._get_agent_display_name(agent_name))
            self.agent_status_table.setItem(row, 0, name_item)
            
            # 状态
            _st = agent_data.get('status') if isinstance(agent_data.get('status'), str) else '未知'
            status_item = QTableWidgetItem(_st)
            status_color = self._get_status_color(_st)
            status_item.setBackground(status_color)
            self.agent_status_table.setItem(row, 1, status_item)
            
            # CPU使用率
            cpu_item = QTableWidgetItem(_fmt_key(agent_data, 'cpu_usage', '.1f', '%'))
            self.agent_status_table.setItem(row, 2, cpu_item)
            
            # 内存使用
            memory_item = QTableWidgetItem(_fmt_key(agent_data, 'memory_usage', '.1f', 'MB'))
            self.agent_status_table.setItem(row, 3, memory_item)
            
            # 响应时间
            response_time_item = QTableWidgetItem(_fmt_key(agent_data, 'response_time', '.2f', '秒'))
            self.agent_status_table.setItem(row, 4, response_time_item)
            
            # 错误率
            error_rate_item = QTableWidgetItem(_fmt_key(agent_data, 'error_rate', '.2f', '%'))
            self.agent_status_table.setItem(row, 5, error_rate_item)
            
            # 最后更新
            _lu = agent_data.get('last_update')
            last_update_item = QTableWidgetItem(
                _lu.strftime('%H:%M:%S') if hasattr(_lu, 'strftime') else "N/A")
            self.agent_status_table.setItem(row, 6, last_update_item)
            
            # 设置行高
            self.agent_status_table.setRowHeight(row, 30)

    def _update_system_metrics(self):
        """系统指标:无Agent数据=未接入,不报0错误假健康。"""
        _agents = [v for v in self._agents_data.values() if isinstance(v, dict)]
        if not _agents:
            for _lbl in self.system_metrics.values():
                _lbl.setText("未接入")
            return
        def _vals(key):
            _lo, _hi = _METRIC_RANGES.get(key, (0.0, None))
            return [x for a in _agents
                    if (x := _valid_metric(a.get(key), _lo, _hi)) is not None]
        def _avg(key):
            _vs = _vals(key)
            return sum(_vs) / len(_vs) if _vs else None
        def _sum(key):
            _vs = _vals(key)
            return sum(_vs) if _vs else None
        _f = lambda v, fmt: format(v, fmt) if v is not None else "N/A"
        self.system_metrics['total_agents'].setText(str(len(_agents)))
        self.system_metrics['running_agents'].setText(
            str(sum(1 for a in _agents if a.get('status') == '运行中')))
        self.system_metrics['total_cpu_usage'].setText(_f(_sum('cpu_usage'), '.1f') + ('%' if _sum('cpu_usage') is not None else ''))
        self.system_metrics['total_memory_usage'].setText(_f(_sum('memory_usage'), '.1f') + ('MB' if _sum('memory_usage') is not None else ''))
        self.system_metrics['avg_response_time'].setText(_f(_avg('response_time'), '.2f') + ('秒' if _avg('response_time') is not None else ''))
        self.system_metrics['overall_error_rate'].setText(_f(_avg('error_rate'), '.2f') + ('%' if _avg('error_rate') is not None else ''))

    def _update_agent_performance_table(self):
        """更新Agent性能表格"""
        # 设置表格行数
        self.agent_performance_table.setRowCount(len(self._agents_data))
        
        # 添加数据
        for row, agent_name in enumerate(self._agents_data.keys()):
            agent_data = self._agents_data.get(agent_name, {})
            if not isinstance(agent_data, dict): agent_data = {}
            
            # Agent名称
            name_item = QTableWidgetItem(self._get_agent_display_name(agent_name))
            self.agent_performance_table.setItem(row, 0, name_item)
            
            # 响应时间
            response_time_item = QTableWidgetItem(_fmt_key(agent_data, 'response_time', '.2f', '秒'))
            self.agent_performance_table.setItem(row, 1, response_time_item)
            
            # 吞吐量
            throughput_item = QTableWidgetItem(_fmt_key(agent_data, 'throughput', '.1f', '/秒'))
            self.agent_performance_table.setItem(row, 2, throughput_item)
            
            # 成功率
            success_rate_item = QTableWidgetItem(_fmt_key(agent_data, 'success_rate', '.2f', '%'))
            self.agent_performance_table.setItem(row, 3, success_rate_item)
            
            # 错误数
            error_count_item = QTableWidgetItem(_fmt_key(agent_data, 'error_count', '.0f'))
            self.agent_performance_table.setItem(row, 4, error_count_item)
            
            # 评分
            score_item = QTableWidgetItem(_fmt_key(agent_data, 'performance_score', '.1f'))
            self.agent_performance_table.setItem(row, 5, score_item)
            
            # 设置行高
            self.agent_performance_table.setRowHeight(row, 30)

    def _update_resource_usage_table(self):
        """更新资源使用表格"""
        # 设置表格行数
        self.resource_usage_table.setRowCount(len(self._agents_data))
        
        # 添加数据
        for row, agent_name in enumerate(self._agents_data.keys()):
            agent_data = self._agents_data.get(agent_name, {})
            if not isinstance(agent_data, dict): agent_data = {}
            
            # Agent名称
            name_item = QTableWidgetItem(self._get_agent_display_name(agent_name))
            self.resource_usage_table.setItem(row, 0, name_item)
            
            # CPU使用率
            cpu_item = QTableWidgetItem(_fmt_key(agent_data, 'cpu_usage', '.1f', '%'))
            self.resource_usage_table.setItem(row, 1, cpu_item)
            
            # 内存使用
            memory_item = QTableWidgetItem(_fmt_key(agent_data, 'memory_usage', '.1f', 'MB'))
            self.resource_usage_table.setItem(row, 2, memory_item)
            
            # 磁盘I/O
            disk_io_item = QTableWidgetItem(_fmt_key(agent_data, 'disk_io', '.1f', 'MB/s'))
            self.resource_usage_table.setItem(row, 3, disk_io_item)
            
            # 网络I/O
            network_io_item = QTableWidgetItem(_fmt_key(agent_data, 'network_io', '.1f', 'MB/s'))
            self.resource_usage_table.setItem(row, 4, network_io_item)
            
            # 负载指数
            load_index_item = QTableWidgetItem(_fmt_key(agent_data, 'load_index', '.2f'))
            self.resource_usage_table.setItem(row, 5, load_index_item)
            
            # 设置行高
            self.resource_usage_table.setRowHeight(row, 30)

    def _update_performance_chart(self):
        """更新性能图表"""
        performance_data = self._meta_data.get('performance_history', {})

        if not isinstance(performance_data, dict):
            performance_data = {}
        _max_len = 0
        for agent_name, line in self.performance_lines.items():
            _raw = performance_data.get(agent_name, {})
            _series = _raw.get('response_time', []) if isinstance(_raw, dict) else []
            if not isinstance(_series, (list, tuple)):
                _series = []
            _clean = [_valid_metric(v) if _valid_metric(v) is not None else float('nan')
                      for v in _series]
            line.set_data(range(len(_clean)), _clean)
            _max_len = max(_max_len, len(_clean))
        max_length = _max_len or 1
        self.performance_ax.set_xlim(0, max_length)

        self.performance_canvas.draw()
    
    def _update_resource_chart(self):
        """更新资源使用图表"""
        resource_data = self._meta_data.get('resource_history', {})

        if not isinstance(resource_data, dict):
            resource_data = {}
        _max_len = 0
        for agent_name, line in self.resource_lines.items():
            _raw = resource_data.get(agent_name, {})
            _series = _raw.get('cpu_usage', []) if isinstance(_raw, dict) else []
            if not isinstance(_series, (list, tuple)):
                _series = []
            _clean = [_valid_metric(v, 0.0, 100.0) if _valid_metric(v, 0.0, 100.0) is not None
                      else float('nan') for v in _series]
            line.set_data(range(len(_clean)), _clean)
            _max_len = max(_max_len, len(_clean))
        max_length = _max_len or 1
        self.resource_ax.set_xlim(0, max_length)

        self.resource_canvas.draw()

    _MAX_LOGS = 1000

    def _prepare_logs(self, logs):
        """清除水位过滤 + 封顶1000(保留最新),截断计数披露。"""
        _logs = [l for l in logs if isinstance(l, dict)] if isinstance(logs, (list, tuple)) else []
        _wm = getattr(self, '_logs_cleared_watermark', None)
        if _wm is not None:
            # 无时间戳记录无法证明是清除后新日志,一并拦截防复活
            _logs = [l for l in _logs
                     if isinstance(l.get('timestamp'), datetime)
                     and l['timestamp'] > _wm]
        if len(_logs) > self._MAX_LOGS:
            self._logs_truncated_count = len(_logs) - self._MAX_LOGS
            _logs = _logs[-self._MAX_LOGS:]
        else:
            self._logs_truncated_count = 0
        return _logs

    def _current_log_filters(self):
        def _txt(attr):
            _c = getattr(self, attr, None)
            try:
                return _c.currentText() if _c is not None else '全部'
            except Exception:
                return '全部'
        return (_txt('log_level_combo'), _txt('log_agent_combo'),
                _txt('log_time_combo'))

    def _filter_log_records(self, logs, level_filter, agent_filter, time_filter):
        _hours = {'最近1小时': 1, '最近6小时': 6, '最近24小时': 24}.get(time_filter)
        _cutoff = datetime.now() - timedelta(hours=_hours) if _hours else None
        _out = []
        for log in logs:
            if level_filter and level_filter != '全部' and log.get('level') != level_filter:
                continue
            if agent_filter and agent_filter != '全部':
                _disp = self._get_agent_display_name(log.get('agent', ''))
                if agent_filter not in (_disp, log.get('agent')) \
                        and not _disp.startswith(agent_filter):
                    continue
            if _cutoff is not None:
                _ts = log.get('timestamp')
                if not isinstance(_ts, datetime) or _ts < _cutoff:
                    continue
            _out.append(log)
        return _out

    def _update_agent_logs(self, level_filter=None, agent_filter=None, time_filter=None):
        """更新Agent日志:按当前过滤真渲染,封顶1000并披露截断。"""
        if not hasattr(self, 'agent_logs_table'):
            return
        if level_filter is None:
            level_filter, agent_filter, time_filter = self._current_log_filters()
        logs = self._prepare_logs(self._meta_data.get('logs', [])
                                  if isinstance(getattr(self, '_meta_data', None), dict) else [])
        # 同步回 meta:清除/截断后的集合为真相源,刷新不复活已清日志
        if isinstance(getattr(self, '_meta_data', None), dict):
            self._meta_data['logs'] = logs
        logs = self._filter_log_records(logs, level_filter, agent_filter, time_filter)
        self._logs_shown_count = len(logs)
        _extra = 1 if getattr(self, '_logs_truncated_count', 0) else 0
        self.agent_logs_table.setRowCount(len(logs) + _extra)
        for row, log in enumerate(logs):
            _lt = log.get('timestamp')
            self.agent_logs_table.setItem(
                row, 0, QTableWidgetItem(_lt.strftime('%H:%M:%S') if hasattr(_lt, 'strftime') else '--'))
            self.agent_logs_table.setItem(
                row, 1, QTableWidgetItem(self._get_agent_display_name(log.get('agent', ''))))
            _level = log.get('level') if isinstance(log.get('level'), str) else 'INFO'
            level_item = QTableWidgetItem(_level)
            level_item.setBackground(self._get_log_level_color(_level))
            self.agent_logs_table.setItem(row, 2, level_item)
            self.agent_logs_table.setItem(
                row, 3, QTableWidgetItem(log.get('message') if isinstance(log.get('message'), str) else ''))
            self.agent_logs_table.setItem(
                row, 4, QTableWidgetItem(log.get('exception') if isinstance(log.get('exception'), str) else ''))
            self.agent_logs_table.setRowHeight(row, 30)
        if _extra:
            _row = len(logs)
            self.agent_logs_table.setItem(_row, 0, QTableWidgetItem('--'))
            self.agent_logs_table.setItem(_row, 1, QTableWidgetItem('--'))
            self.agent_logs_table.setItem(_row, 2, QTableWidgetItem('INFO'))
            self.agent_logs_table.setItem(
                _row, 3, QTableWidgetItem(
                    f"日志已封顶{self._MAX_LOGS}条,截断{self._logs_truncated_count}条旧日志"))
            self.agent_logs_table.setItem(_row, 4, QTableWidgetItem(''))

    def _check_agent_alerts(self):
        """检查Agent告警"""
        # 检查每个Agent的状态
        for agent_name, agent_data in self._agents_data.items():
            # 检查CPU使用率
            cpu_usage = _valid_metric(agent_data.get('cpu_usage'), 0.0, 100.0) if isinstance(agent_data, dict) else None
            if cpu_usage is not None and cpu_usage > 80:
                self.agent_alert.emit(
                    "warning", 
                    f"{self._get_agent_display_name(agent_name)} CPU使用率过高: {cpu_usage:.1f}%"
                )
            
            # 检查内存使用
            memory_usage = _valid_metric(agent_data.get('memory_usage')) if isinstance(agent_data, dict) else None
            if memory_usage is not None and memory_usage > 1024:
                self.agent_alert.emit(
                    "warning", 
                    f"{self._get_agent_display_name(agent_name)} 内存使用过高: {memory_usage:.1f}MB"
                )
            
            # 检查响应时间
            response_time = _valid_metric(agent_data.get('response_time')) if isinstance(agent_data, dict) else None
            if response_time is not None and response_time > 2.0:
                self.agent_alert.emit(
                    "warning", 
                    f"{self._get_agent_display_name(agent_name)} 响应时间过长: {response_time:.2f}秒"
                )
            
            # 检查错误率
            error_rate = _valid_metric(agent_data.get('error_rate'), 0.0, 100.0) if isinstance(agent_data, dict) else None
            if error_rate is not None and error_rate > 0.05:
                self.agent_alert.emit(
                    "warning", 
                    f"{self._get_agent_display_name(agent_name)} 错误率过高: {error_rate:.2f}%"
                )

    def _filter_agents(self, filter_text):
        """过滤Agent"""
        # 更新表格
        self._update_agent_status_table()

    def _filter_agents_by_name(self, filter_text):
        """根据名称过滤Agent;meta键不在_agents_data内,天然排除。"""
        _map = {"舆情分析": 'sentiment_agent', "新闻分析": 'news_agent',
                "技术分析": 'technical_agent', "风险评估": 'risk_agent',
                "融合引擎": 'fusion_engine'}
        if filter_text in _map:
            _n = _map[filter_text]
            return [_n] if _n in self._agents_data else []
        return list(self._agents_data.keys())

    def _get_agent_display_name(self, agent_name):
        """获取Agent的显示名称"""
        name_map = {
            'sentiment_agent': '舆情分析Agent',
            'news_agent': '新闻分析Agent',
            'technical_agent': '技术分析Agent',
            'risk_agent': '风险评估Agent',
            'fusion_engine': '信号融合引擎'
        }
        return name_map.get(agent_name, agent_name if isinstance(agent_name, str) else '--')

    def _get_status_color(self, status):
        """获取状态颜色"""
        if status == '运行中':
            return QColor(46, 204, 113, 100)  # 绿色
        elif status == '空闲':
            return QColor(52, 152, 219, 100)  # 蓝色
        elif status == '停止':
            return QColor(149, 165, 166, 100)  # 灰色
        elif status == '错误':
            return QColor(231, 76, 60, 100)  # 红色
        else:
            return QColor(241, 196, 15, 100)  # 黄色

    def _get_log_level_color(self, level):
        """获取日志级别颜色"""
        if level == 'DEBUG':
            return QColor(52, 152, 219, 100)  # 蓝色
        elif level == 'INFO':
            return QColor(46, 204, 113, 100)  # 绿色
        elif level == 'WARNING':
            return QColor(241, 196, 15, 100)  # 黄色
        elif level == 'ERROR':
            return QColor(230, 126, 34, 100)  # 橙色
        elif level == 'CRITICAL':
            return QColor(231, 76, 60, 100)  # 红色
        else:
            return QColor(189, 195, 199, 100)  # 浅灰色

    def _filter_logs(self):
        """过滤日志"""
        try:
            level_filter = self.log_level_combo.currentText()
            agent_filter = self.log_agent_combo.currentText()
            time_filter = self.log_time_combo.currentText()

            self._update_logs_display(level_filter, agent_filter, time_filter)
            logger.debug(f"日志过滤: 级别={level_filter}, Agent={agent_filter}, 时间={time_filter}")
        except Exception as e:
            logger.error(f"日志过滤失败: {e}")

    def _clear_logs(self):
        """清除日志:同步清 _meta_data 并记水位,刷新/新数据不复活旧日志。"""
        try:
            _logs = []
            if isinstance(getattr(self, '_meta_data', None), dict):
                _logs = self._meta_data.get('logs') or []
                self._meta_data['logs'] = []
            _times = [l['timestamp'] for l in _logs
                      if isinstance(l, dict) and isinstance(l.get('timestamp'), datetime)]
            self._logs_cleared_watermark = max(_times) if _times else datetime.now()
            self._logs_truncated_count = 0
            self.agent_logs_table.setRowCount(0)
            logger.info("日志已清除")
        except Exception as e:
            logger.error(f"清除日志失败: {e}")

    def _update_logs_display(self, level_filter: str, agent_filter: str, time_filter: str):
        """更新日志显示:真过滤渲染。"""
        if not hasattr(self, 'agent_logs_table'):
            return
        try:
            self._update_agent_logs(level_filter, agent_filter, time_filter)
        except Exception as e:
            logger.error(f"更新日志显示失败: {e}")

    def _toggle_realtime_update(self, enabled):
        """切换实时更新"""
        if enabled:
            self._update_timer.start(10000)  # 10秒
        else:
            self._update_timer.stop()

    def closeEvent(self, event):
        """关闭事件处理"""
        # 停止定时器
        self._update_timer.stop()
        
        # 调用父类关闭事件
        super().closeEvent(event)