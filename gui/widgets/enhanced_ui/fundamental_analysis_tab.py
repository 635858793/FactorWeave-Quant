#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
基本面分析标签页
提供财务报表、公司公告、分析师评级等基本面数据的分析和展示
"""

import asyncio
from datetime import datetime, timedelta
from typing import Dict, Any, List, Optional
from PyQt5.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QTableWidget, QTableWidgetItem,
    QTabWidget, QFrame, QPushButton, QComboBox, QDateEdit, QTextEdit,
    QGroupBox, QGridLayout, QProgressBar, QSplitter, QScrollArea,
    QTreeWidget, QTreeWidgetItem, QCheckBox, QSpinBox
)
from PyQt5.QtCore import Qt, QTimer, pyqtSignal, QThread, pyqtSlot, QDate
from PyQt5.QtGui import QFont, QColor, QPalette, QPixmap, QIcon
import matplotlib.pyplot as plt
from matplotlib.backends.backend_qt5agg import FigureCanvasQTAgg as FigureCanvas
from matplotlib.figure import Figure
import pandas as pd
import numpy as np
from loguru import logger

from core.services.fundamental_data_manager import FundamentalDataManager
from core.services.announcement_parser import AnnouncementParser
from core.plugin_types import DataType, AssetType


class FinancialReportChart(FigureCanvas):
    """财务报表图表"""

    def __init__(self, parent=None, width=8, height=6, dpi=100):
        self.fig = Figure(figsize=(width, height), dpi=dpi, facecolor='white')
        super().__init__(self.fig)
        self.setParent(parent)

        # 创建子图
        self.ax1 = self.fig.add_subplot(221)  # 营收和利润
        self.ax2 = self.fig.add_subplot(222)  # 资产负债
        self.ax3 = self.fig.add_subplot(223)  # 现金流
        self.ax4 = self.fig.add_subplot(224)  # 财务比率

        self.setup_charts()

    def setup_charts(self):
        """设置图表样式"""
        # 设置中文字体
        plt.rcParams['font.sans-serif'] = ['SimHei', 'Microsoft YaHei']
        plt.rcParams['axes.unicode_minus'] = False

        # 营收和利润
        self.ax1.set_title('营收与净利润趋势', fontsize=10, fontweight='bold')
        self.ax1.set_ylabel('金额(万元)')
        self.ax1.grid(True, alpha=0.3)

        # 资产负债
        self.ax2.set_title('资产负债结构', fontsize=10, fontweight='bold')
        self.ax2.set_ylabel('金额(万元)')
        self.ax2.grid(True, alpha=0.3)

        # 现金流
        self.ax3.set_title('现金流量分析', fontsize=10, fontweight='bold')
        self.ax3.set_ylabel('金额(万元)')
        self.ax3.grid(True, alpha=0.3)

        # 财务比率
        self.ax4.set_title('关键财务比率', fontsize=10, fontweight='bold')
        self.ax4.set_ylabel('比率')
        self.ax4.grid(True, alpha=0.3)

        self.fig.tight_layout()

    def update_financial_data(self, financial_data: List[Dict]):
        """更新财务数据图表"""
        try:
            if not financial_data:
                for ax in [self.ax1, self.ax2, self.ax3, self.ax4]:
                    ax.clear()
                self.setup_charts()
                self.ax1.text(0.5, 0.5, '暂无真实财务数据', ha='center', va='center', transform=self.ax1.transAxes)
                self.draw_idle()
                return

            # 清空之前的图表
            for ax in [self.ax1, self.ax2, self.ax3, self.ax4]:
                ax.clear()

            self.setup_charts()

            # 准备数据
            periods = [item.get('period', '') for item in financial_data]
            revenues = [(item.get('revenue') / 10000 if isinstance(item.get('revenue'),(int,float)) and item.get('revenue')==item.get('revenue') else float('nan')) for item in financial_data]  # 转换为万元
            net_profits = [(item.get('net_profit') / 10000 if isinstance(item.get('net_profit'),(int,float)) and item.get('net_profit')==item.get('net_profit') else float('nan')) for item in financial_data]
            total_assets = [(item.get('total_assets') / 10000 if isinstance(item.get('total_assets'),(int,float)) and item.get('total_assets')==item.get('total_assets') else float('nan')) for item in financial_data]
            total_liabilities = [(item.get('total_liabilities') / 10000 if isinstance(item.get('total_liabilities'),(int,float)) and item.get('total_liabilities')==item.get('total_liabilities') else float('nan')) for item in financial_data]
            operating_cash_flow = [(item.get('operating_cash_flow') / 10000 if isinstance(item.get('operating_cash_flow'),(int,float)) and item.get('operating_cash_flow')==item.get('operating_cash_flow') else float('nan')) for item in financial_data]

            # 绘制营收和利润
            self.ax1.plot(periods, revenues, 'b-o', label='营业收入', linewidth=2)
            self.ax1.plot(periods, net_profits, 'r-s', label='净利润', linewidth=2)
            self.ax1.legend()
            self.ax1.tick_params(axis='x', rotation=45)

            # 绘制资产负债
            self.ax2.bar(periods, total_assets, alpha=0.7, label='总资产', color='#3498DB')
            self.ax2.bar(periods, total_liabilities, alpha=0.7, label='总负债', color='#E74C3C')
            self.ax2.legend()
            self.ax2.tick_params(axis='x', rotation=45)

            # 绘制现金流
            colors = ['#95A5A6' if cf != cf else ('#27AE60' if cf >= 0 else '#E74C3C') for cf in operating_cash_flow]
            self.ax3.bar(periods, operating_cash_flow, alpha=0.7, color=colors, label='经营现金流')
            self.ax3.axhline(y=0, color='black', linestyle='-', alpha=0.3)
            self.ax3.legend()
            self.ax3.tick_params(axis='x', rotation=45)

            # 计算并绘制财务比率
            roa = [(np / ta * 100) if ta==ta and ta not in (0,) and np==np else float('nan') for np, ta in zip(net_profits, total_assets)]
            debt_ratio = [(tl / ta * 100) if ta==ta and ta not in (0,) and tl==tl else float('nan') for tl, ta in zip(total_liabilities, total_assets)]

            self.ax4.plot(periods, roa, 'g-o', label='ROA(%)', linewidth=2)
            self.ax4.plot(periods, debt_ratio, 'orange', marker='s', label='资产负债率(%)', linewidth=2)
            self.ax4.legend()
            self.ax4.tick_params(axis='x', rotation=45)

            self.fig.tight_layout()
            self.draw()

        except Exception as e:
            logger.error(f"更新财务数据图表失败: {e}")


class FundamentalAnalysisTab(QWidget):
    """
    基本面分析标签页
    集成财务报表、公司公告、分析师评级等基本面数据分析功能
    """

    # 信号定义
    analysis_completed = pyqtSignal(dict)      # 分析完成信号
    data_updated = pyqtSignal(str, dict)       # 数据更新信号
    error_occurred = pyqtSignal(str)           # 错误信号

    def __init__(self, parent=None, fundamental_manager: FundamentalDataManager = None,
                 announcement_parser: AnnouncementParser = None):
        super().__init__(parent)

        self.fundamental_manager = fundamental_manager
        self.announcement_parser = announcement_parser
        self.current_symbol = None
        self._fetch_generation = 0
        self._fetch_tasks = set()  # 在途 fetch 回执跟踪,防任务被 GC/异常无声丢失
        self._fetch_errors = []

        # 数据缓存
        self.financial_data_cache = {}
        self.announcement_cache = {}
        self.rating_cache = {}

        # 分析结果
        self.analysis_results = {}

        self.init_ui()

        logger.info("FundamentalAnalysisTab 初始化完成")

    def init_ui(self):
        """初始化用户界面"""
        layout = QVBoxLayout(self)
        layout.setContentsMargins(5, 5, 5, 5)
        layout.setSpacing(5)

        # 控制面板
        control_panel = self._create_control_panel()
        layout.addWidget(control_panel)

        # 主要内容标签页
        main_tabs = QTabWidget()

        # 财务报表标签页
        financial_tab = self._create_financial_tab()
        main_tabs.addTab(financial_tab, "财务报表")

        # 公司公告标签页
        announcement_tab = self._create_announcement_tab()
        main_tabs.addTab(announcement_tab, "📢 公司公告")

        # 分析师评级标签页
        rating_tab = self._create_rating_tab()
        main_tabs.addTab(rating_tab, "[STAR] 分析师评级")

        # 综合分析标签页
        analysis_tab = self._create_analysis_tab()
        main_tabs.addTab(analysis_tab, "综合分析")
        layout.addWidget(main_tabs)

    def _create_control_panel(self) -> QWidget:
        """创建控制面板"""
        panel = QFrame()
        panel.setFrameStyle(QFrame.StyledPanel)
        panel.setMaximumHeight(60)

        layout = QHBoxLayout(panel)

        # 股票代码
        layout.addWidget(QLabel("股票代码:"))
        self.symbol_combo = QComboBox()
        self.symbol_combo.setEditable(True)
        self.symbol_combo.addItems(["000001", "000002", "600000", "600036", "000858"])
        self.symbol_combo.currentTextChanged.connect(self._on_symbol_changed)
        layout.addWidget(self.symbol_combo)

        # 报告期数
        layout.addWidget(QLabel("报告期数:"))
        self.periods_spin = QSpinBox()
        self.periods_spin.setRange(1, 20)
        self.periods_spin.setValue(8)
        layout.addWidget(self.periods_spin)

        # 日期范围
        layout.addWidget(QLabel("开始日期:"))
        self.start_date = QDateEdit()
        self.start_date.setDate(QDate.currentDate().addYears(-2))
        self.start_date.setCalendarPopup(True)
        layout.addWidget(self.start_date)

        layout.addWidget(QLabel("结束日期:"))
        self.end_date = QDateEdit()
        self.end_date.setDate(QDate.currentDate())
        self.end_date.setCalendarPopup(True)
        layout.addWidget(self.end_date)

        layout.addStretch()

        # 刷新按钮
        self.refresh_btn = QPushButton("刷新数据")
        self.refresh_btn.clicked.connect(self._refresh_all_data)
        layout.addWidget(self.refresh_btn)

        # 分析按钮
        self.analyze_btn = QPushButton("综合分析")
        self.analyze_btn.clicked.connect(self._perform_comprehensive_analysis)
        layout.addWidget(self.analyze_btn)

        return panel

    def _create_financial_tab(self) -> QWidget:
        """创建财务报表标签页"""
        widget = QWidget()
        layout = QVBoxLayout(widget)

        # 报表类型选择
        report_panel = QFrame()
        report_layout = QHBoxLayout(report_panel)

        report_layout.addWidget(QLabel("报表类型:"))
        self.report_type_combo = QComboBox()
        self.report_type_combo.addItems([
            "利润表", "资产负债表", "现金流量表", "财务指标"
        ])
        self.report_type_combo.currentTextChanged.connect(self._on_report_type_changed)
        report_layout.addWidget(self.report_type_combo)

        report_layout.addStretch()

        # 导出按钮
        export_btn = QPushButton("导出报表")
        export_btn.clicked.connect(self._export_financial_data)
        report_layout.addWidget(export_btn)

        layout.addWidget(report_panel)

        # 分割器：表格和图表
        splitter = QSplitter(Qt.Vertical)

        # 财务数据表格
        self.financial_table = QTableWidget()
        self.financial_table.setAlternatingRowColors(True)
        splitter.addWidget(self.financial_table)

        # 财务图表
        self.financial_chart = FinancialReportChart()
        splitter.addWidget(self.financial_chart)

        # 设置分割比例
        splitter.setSizes([300, 400])
        layout.addWidget(splitter)

        return widget

    def _create_announcement_tab(self) -> QWidget:
        """创建公司公告标签页"""
        widget = QWidget()
        layout = QVBoxLayout(widget)

        # 公告过滤面板
        filter_panel = QFrame()
        filter_layout = QHBoxLayout(filter_panel)

        filter_layout.addWidget(QLabel("公告类型:"))
        self.announcement_type_combo = QComboBox()
        self.announcement_type_combo.addItems([
            "全部", "年报", "分红", "增发", "股权激励", "重大合同", "高管变动"
        ])
        self.announcement_type_combo.currentTextChanged.connect(self._filter_announcements)
        filter_layout.addWidget(self.announcement_type_combo)

        filter_layout.addWidget(QLabel("重要性:"))
        self.importance_combo = QComboBox()
        self.importance_combo.addItems(["全部", "重大", "重要", "一般"])
        self.importance_combo.currentTextChanged.connect(self._filter_announcements)
        filter_layout.addWidget(self.importance_combo)

        filter_layout.addStretch()

        # 智能分析按钮
        smart_analysis_btn = QPushButton("智能分析")
        smart_analysis_btn.clicked.connect(self._perform_announcement_analysis)
        filter_layout.addWidget(smart_analysis_btn)

        layout.addWidget(filter_panel)

        # 分割器：公告列表和详情
        splitter = QSplitter(Qt.Horizontal)

        # 公告列表
        announcement_list_group = QGroupBox("公告列表")
        announcement_list_layout = QVBoxLayout(announcement_list_group)

        self.announcement_table = QTableWidget()
        self.announcement_table.setColumnCount(5)
        self.announcement_table.setHorizontalHeaderLabels([
            "日期", "标题", "类型", "重要性", "影响"
        ])
        self.announcement_table.setAlternatingRowColors(True)
        self.announcement_table.itemSelectionChanged.connect(self._on_announcement_selected)
        announcement_list_layout.addWidget(self.announcement_table)

        splitter.addWidget(announcement_list_group)

        # 公告详情
        detail_group = QGroupBox("公告详情")
        detail_layout = QVBoxLayout(detail_group)

        # 公告标题和基本信息
        self.announcement_title = QLabel("选择公告查看详情")
        self.announcement_title.setFont(QFont("Arial", 12, QFont.Bold))
        self.announcement_title.setWordWrap(True)
        detail_layout.addWidget(self.announcement_title)

        # 关键信息提取
        key_info_group = QGroupBox("关键信息")
        key_info_layout = QGridLayout(key_info_group)

        self.key_info_labels = {}
        key_items = [
            ("公告日期", "date"),
            ("公告类型", "category"),
            ("重要性评级", "importance"),
            ("涉及金额", "amount"),
            ("影响评估", "impact")
        ]

        for i, (label, key) in enumerate(key_items):
            key_info_layout.addWidget(QLabel(f"{label}:"), i, 0)
            value_label = QLabel("--")
            value_label.setStyleSheet("font-weight: bold; color: #2E86AB;")
            key_info_layout.addWidget(value_label, i, 1)
            self.key_info_labels[key] = value_label

        detail_layout.addWidget(key_info_group)

        # 公告内容
        self.announcement_content = QTextEdit()
        self.announcement_content.setMaximumHeight(200)
        self.announcement_content.setReadOnly(True)
        detail_layout.addWidget(self.announcement_content)

        splitter.addWidget(detail_group)

        # 设置分割比例
        splitter.setSizes([400, 300])
        layout.addWidget(splitter)

        return widget

    def _create_rating_tab(self) -> QWidget:
        """创建分析师评级标签页"""
        widget = QWidget()
        layout = QVBoxLayout(widget)

        # 评级统计面板
        stats_panel = QFrame()
        stats_layout = QGridLayout(stats_panel)

        # 评级统计标签
        self.rating_stats_labels = {}
        stats_items = [
            ("买入评级", "buy_count", 0, 0),
            ("持有评级", "hold_count", 0, 1),
            ("卖出评级", "sell_count", 0, 2),
            ("平均目标价", "avg_target_price", 1, 0),
            ("最高目标价", "max_target_price", 1, 1),
            ("最低目标价", "min_target_price", 1, 2)
        ]

        for label, key, row, col in stats_items:
            stats_layout.addWidget(QLabel(f"{label}:"), row, col * 2)
            value_label = QLabel("--")
            value_label.setStyleSheet("font-weight: bold; color: #2E86AB;")
            stats_layout.addWidget(value_label, row, col * 2 + 1)
            self.rating_stats_labels[key] = value_label

        layout.addWidget(stats_panel)

        # 评级详情表格
        rating_group = QGroupBox("分析师评级详情")
        rating_layout = QVBoxLayout(rating_group)

        self.rating_table = QTableWidget()
        self.rating_table.setColumnCount(6)
        self.rating_table.setHorizontalHeaderLabels([
            "日期", "机构", "分析师", "评级", "目标价", "理由"
        ])
        self.rating_table.setAlternatingRowColors(True)
        rating_layout.addWidget(self.rating_table)

        layout.addWidget(rating_group)

        return widget

    def _create_analysis_tab(self) -> QWidget:
        """创建综合分析标签页"""
        widget = QWidget()
        layout = QVBoxLayout(widget)

        # 分析结果概览
        overview_group = QGroupBox("分析概览")
        overview_layout = QGridLayout(overview_group)

        # 综合评分
        self.overall_score_label = QLabel("--")
        self.overall_score_label.setFont(QFont("Arial", 24, QFont.Bold))
        self.overall_score_label.setAlignment(Qt.AlignCenter)
        self.overall_score_label.setStyleSheet("color: #2E86AB; border: 2px solid #2E86AB; border-radius: 10px; padding: 10px;")
        overview_layout.addWidget(QLabel("综合评分:"), 0, 0)
        overview_layout.addWidget(self.overall_score_label, 0, 1)

        # 投资建议
        self.investment_advice_label = QLabel("--")
        self.investment_advice_label.setFont(QFont("Arial", 16, QFont.Bold))
        self.investment_advice_label.setAlignment(Qt.AlignCenter)
        overview_layout.addWidget(QLabel("投资建议:"), 0, 2)
        overview_layout.addWidget(self.investment_advice_label, 0, 3)

        layout.addWidget(overview_group)

        # 详细分析结果
        analysis_tabs = QTabWidget()

        # 财务健康度分析
        financial_health_tab = self._create_financial_health_tab()
        analysis_tabs.addTab(financial_health_tab, "财务健康度")

        # 成长性分析
        growth_tab = self._create_growth_analysis_tab()
        analysis_tabs.addTab(growth_tab, "成长性分析")

        # 估值分析
        valuation_tab = self._create_valuation_analysis_tab()
        analysis_tabs.addTab(valuation_tab, "估值分析")

        # 风险分析
        risk_tab = self._create_risk_analysis_tab()
        analysis_tabs.addTab(risk_tab, "风险分析")

        layout.addWidget(analysis_tabs)

        return widget

    def _create_financial_health_tab(self) -> QWidget:
        """创建财务健康度分析标签页"""
        widget = QWidget()
        layout = QVBoxLayout(widget)

        # 财务健康度指标
        health_group = QGroupBox("财务健康度指标")
        health_layout = QGridLayout(health_group)

        self.health_indicators = {}
        health_items = [
            ("资产负债率", "debt_ratio"),
            ("流动比率", "current_ratio"),
            ("速动比率", "quick_ratio"),
            ("净资产收益率", "roe"),
            ("总资产收益率", "roa"),
            ("毛利率", "gross_margin"),
            ("净利率", "net_margin"),
            ("现金比率", "cash_ratio")
        ]

        for i, (label, key) in enumerate(health_items):
            row, col = i // 2, (i % 2) * 2
            health_layout.addWidget(QLabel(f"{label}:"), row, col)

            value_label = QLabel("--")
            value_label.setStyleSheet("font-weight: bold; color: #2E86AB;")
            health_layout.addWidget(value_label, row, col + 1)

            self.health_indicators[key] = value_label

        layout.addWidget(health_group)

        # 健康度评分
        score_group = QGroupBox("健康度评分")
        score_layout = QHBoxLayout(score_group)

        self.health_score_progress = QProgressBar()
        self.health_score_progress.setRange(0, 100)
        self.health_score_progress.setTextVisible(True)
        self.health_score_progress.setFormat('未评估')
        score_layout.addWidget(self.health_score_progress)

        layout.addWidget(score_group)

        layout.addStretch()

        return widget

    def _create_growth_analysis_tab(self) -> QWidget:
        """创建成长性分析标签页"""
        widget = QWidget()
        layout = QVBoxLayout(widget)

        # 成长性指标
        growth_group = QGroupBox("成长性指标")
        growth_layout = QGridLayout(growth_group)

        self.growth_indicators = {}
        growth_items = [
            ("营收增长率", "revenue_growth"),
            ("净利润增长率", "profit_growth"),
            ("总资产增长率", "asset_growth"),
            ("净资产增长率", "equity_growth"),
            ("每股收益增长率", "eps_growth"),
            ("每股净资产增长率", "bps_growth")
        ]

        for i, (label, key) in enumerate(growth_items):
            row, col = i // 2, (i % 2) * 2
            growth_layout.addWidget(QLabel(f"{label}:"), row, col)

            value_label = QLabel("--")
            value_label.setStyleSheet("font-weight: bold; color: #2E86AB;")
            growth_layout.addWidget(value_label, row, col + 1)

            self.growth_indicators[key] = value_label

        layout.addWidget(growth_group)

        # 成长性评分
        growth_score_group = QGroupBox("成长性评分")
        growth_score_layout = QHBoxLayout(growth_score_group)

        self.growth_score_progress = QProgressBar()
        self.growth_score_progress.setRange(0, 100)
        self.growth_score_progress.setTextVisible(True)
        self.growth_score_progress.setFormat('未评估')
        growth_score_layout.addWidget(self.growth_score_progress)

        layout.addWidget(growth_score_group)

        layout.addStretch()

        return widget

    def _create_valuation_analysis_tab(self) -> QWidget:
        """创建估值分析标签页"""
        widget = QWidget()
        layout = QVBoxLayout(widget)

        # 估值指标
        valuation_group = QGroupBox("估值指标")
        valuation_layout = QGridLayout(valuation_group)

        self.valuation_indicators = {}
        valuation_items = [
            ("市盈率(PE)", "pe_ratio"),
            ("市净率(PB)", "pb_ratio"),
            ("市销率(PS)", "ps_ratio"),
            ("企业价值倍数(EV/EBITDA)", "ev_ebitda"),
            ("PEG比率", "peg_ratio"),
            ("股息收益率", "dividend_yield")
        ]

        for i, (label, key) in enumerate(valuation_items):
            row, col = i // 2, (i % 2) * 2
            valuation_layout.addWidget(QLabel(f"{label}:"), row, col)

            value_label = QLabel("--")
            value_label.setStyleSheet("font-weight: bold; color: #2E86AB;")
            valuation_layout.addWidget(value_label, row, col + 1)

            self.valuation_indicators[key] = value_label

        layout.addWidget(valuation_group)

        # 估值评分
        valuation_score_group = QGroupBox("估值水平")
        valuation_score_layout = QHBoxLayout(valuation_score_group)

        self.valuation_level_label = QLabel("--")
        self.valuation_level_label.setFont(QFont("Arial", 16, QFont.Bold))
        self.valuation_level_label.setAlignment(Qt.AlignCenter)
        valuation_score_layout.addWidget(self.valuation_level_label)

        layout.addWidget(valuation_score_group)

        layout.addStretch()

        return widget

    def _create_risk_analysis_tab(self) -> QWidget:
        """创建风险分析标签页"""
        widget = QWidget()
        layout = QVBoxLayout(widget)

        # 风险指标
        risk_group = QGroupBox("风险指标")
        risk_layout = QGridLayout(risk_group)

        self.risk_indicators = {}
        risk_items = [
            ("财务风险", "financial_risk"),
            ("经营风险", "operational_risk"),
            ("市场风险", "market_risk"),
            ("流动性风险", "liquidity_risk"),
            ("信用风险", "credit_risk"),
            ("政策风险", "policy_risk")
        ]

        for i, (label, key) in enumerate(risk_items):
            row, col = i // 2, (i % 2) * 2
            risk_layout.addWidget(QLabel(f"{label}:"), row, col)

            value_label = QLabel("--")
            value_label.setStyleSheet("font-weight: bold; color: #E74C3C;")
            risk_layout.addWidget(value_label, row, col + 1)

            self.risk_indicators[key] = value_label

        layout.addWidget(risk_group)

        # 风险等级
        risk_level_group = QGroupBox("综合风险等级")
        risk_level_layout = QHBoxLayout(risk_level_group)

        self.risk_level_label = QLabel("--")
        self.risk_level_label.setFont(QFont("Arial", 16, QFont.Bold))
        self.risk_level_label.setAlignment(Qt.AlignCenter)
        risk_level_layout.addWidget(self.risk_level_label)

        layout.addWidget(risk_level_group)

        layout.addStretch()

        return widget

    def _clear_financial(self):
        self.financial_table.setRowCount(0)
        try: self.financial_chart.update_financial_data([])
        except Exception: pass
    def _clear_announcements(self):
        self._announcement_display = []
        self._announcement_display_key = None
        self.announcement_table.setRowCount(0)
        self.announcement_title.setText("选择公告查看详情"); self.announcement_content.clear()
        for _l in self.key_info_labels.values(): _l.setText("--")
    def _clear_ratings(self):
        self.rating_table.setRowCount(0)
        for _l in self.rating_stats_labels.values(): _l.setText("--")
    @staticmethod
    def _records_identity_bad(records, symbol) -> bool:
        """全身份键互核:任一键空/冲突/与当前标的不一致即坏(不只首列)。"""
        from core.symbol_identity import identity_conflict
        for _r in (records or []):
            if not isinstance(_r, dict):
                return True
            _present = [k for k in ('symbol', 'code', 'stock_code', 'ts_code', 'ticker')
                        if k in _r]
            if not _present:
                continue
            _vals = [_r[k] for k in _present]
            if any(v is None or str(v).strip().lower() in ('', 'nan', 'none', '<na>')
                   for v in _vals) or identity_conflict(_vals + [symbol]):
                return True
        return False

    def _schedule_fetch(self, coro):
        try:
            _loop = asyncio.get_running_loop()
        except RuntimeError:
            coro.close()
            self.error_occurred.emit("基本面数据通道未接入事件循环,无法刷新(旧数据已清除)")
            return False
        _task = _loop.create_task(coro)
        if not hasattr(self, '_fetch_tasks'):
            self._fetch_tasks = set(); self._fetch_errors = []
        self._fetch_tasks.add(_task)
        if hasattr(self, 'refresh_btn'):
            self.refresh_btn.setEnabled(False)
            self.refresh_btn.setText("刷新中...")
        def _done(_t, _self=self):
            _self._fetch_tasks.discard(_t)
            if _t.cancelled():
                _err = "基本面数据获取已取消"
                _self._fetch_errors.append(_err)
                _self.error_occurred.emit(_err)
            elif _t.exception() is not None:
                _err = f"基本面数据获取失败: {_t.exception()}"
                _self._fetch_errors.append(_err)
                _self.error_occurred.emit(_err)
                logger.error(_err)
            if not _self._fetch_tasks and hasattr(_self, 'refresh_btn'):
                _self.refresh_btn.setEnabled(True)
                _self.refresh_btn.setText("刷新数据")
        _task.add_done_callback(_done)
        return True
    def _on_symbol_changed(self, symbol: str):
        """股票代码变更处理"""
        if symbol and symbol != self.current_symbol:
            self.current_symbol = symbol
            self._fetch_generation += 1  # 在途旧股结果作废
            self._clear_all_data()
            logger.info(f"基本面分析股票代码已切换到: {symbol}")

    def _on_report_type_changed(self, report_type: str):
        self._clear_financial()
        self._fetch_generation+=1
        if not self.fundamental_manager:
            self.error_occurred.emit("基本面数据服务未接入"); return
        self._schedule_fetch(self._fetch_financial_data(self._fetch_generation,self.current_symbol))
        logger.debug(f"财务报表类型已切换到: {report_type}")

    def _refresh_all_data(self):
        """刷新所有数据"""
        if not self.current_symbol:
            self.error_occurred.emit("请先选择股票代码")
            return

        if not self.fundamental_manager:
            self._clear_financial(); self._clear_announcements(); self._clear_ratings()
            self.error_occurred.emit("基本面数据服务未接入,无法刷新"); return
        try:
            self._fetch_generation += 1
            _gen, _sym = self._fetch_generation, self.current_symbol
            if not self._schedule_fetch(self._fetch_financial_data(_gen, _sym)):
                self._clear_financial(); self._clear_announcements(); self._clear_ratings(); return
            self._schedule_fetch(self._fetch_announcement_data(_gen, _sym))
            self._schedule_fetch(self._fetch_rating_data(_gen, _sym))

            logger.info(f"开始刷新 {self.current_symbol} 的基本面数据")

        except Exception as e:
            self.error_occurred.emit(f"刷新数据失败: {str(e)}")
            logger.error(f"刷新基本面数据失败: {e}")

    async def _fetch_financial_data(self, _gen=None, _sym=None):
        """获取财务数据"""
        if not self.fundamental_manager:
            return
        _sym = _sym or self.current_symbol
        _gen = self._fetch_generation if _gen is None else _gen

        try:
            periods = self.periods_spin.value()
            _rt={'利润表':'income_statement','资产负债表':'balance_sheet','现金流量表':'cash_flow','财务指标':'financial_indicators'}.get(self.report_type_combo.currentText(),'income_statement')
            income_data = await self.fundamental_manager.get_financial_statements(
                symbol=_sym,
                report_type=_rt,
                periods=periods,
                asset_type=AssetType.STOCK_A, as_of='latest'
            )

            if _gen != self._fetch_generation or _sym != self.current_symbol:
                return  # 切股/新刷新后旧结果丢弃,不串股
            _empty = income_data is None or (hasattr(income_data,'empty') and income_data.empty) or (isinstance(income_data,(list,dict)) and not income_data)
            _idbad=False
            try:
                _recs=self._records_from(income_data) if not _empty else []
                _idbad=self._records_identity_bad(_recs, _sym)
            except Exception: _idbad=True
            if not _empty and not _idbad:
                self._fin_key=(_sym,_rt,periods)
                self.financial_data_cache[self._fin_key] = income_data
                while len(self.financial_data_cache) > 128:
                    self.financial_data_cache.pop(next(iter(self.financial_data_cache)))
                self._update_financial_table()
                self._update_financial_chart()

                logger.info(f"获取 {self.current_symbol} 财务数据成功")
            else:
                self._clear_financial(); self.error_occurred.emit("财务数据获取失败/无数据")
        except Exception as e:
            self._clear_financial(); self.error_occurred.emit(f"财务数据获取失败: {e}")
            logger.error(f"获取财务数据失败: {e}")

    async def _fetch_announcement_data(self, _gen=None, _sym=None):
        """获取公告数据"""
        if not self.fundamental_manager:
            return
        _sym = _sym or self.current_symbol
        _gen = self._fetch_generation if _gen is None else _gen

        try:
            start_date = self.start_date.date().toPyDate()
            end_date = self.end_date.date().toPyDate()

            announcements = await self.fundamental_manager.get_company_announcements(
                symbol=_sym,
                start_date=datetime.combine(start_date, datetime.min.time()),
                end_date=datetime.combine(end_date, datetime.min.time())
            )

            if _gen != self._fetch_generation or _sym != self.current_symbol:
                return
            if announcements is not None and self._records_identity_bad(
                    self._records_from(announcements), _sym):
                self._clear_announcements()
                self.error_occurred.emit("公告身份列冲突,已丢弃")
            elif announcements is not None:
                self._ann_key=(_sym,str(start_date),str(end_date))
                if announcements: self.announcement_cache[self._ann_key] = announcements
                else: self.announcement_cache.pop(self._ann_key,None); self._clear_announcements()
                while len(self.announcement_cache) > 128:
                    self.announcement_cache.pop(next(iter(self.announcement_cache)))
                self._update_announcement_table()

                logger.info(f"获取 {self.current_symbol} 公告数据成功，共 {len(announcements)} 条")
            else:
                self._clear_announcements()
        except Exception as e:
            self._clear_announcements()
            logger.error(f"获取公告数据失败: {e}")

    async def _fetch_rating_data(self, _gen=None, _sym=None):
        """获取评级数据"""
        if not self.fundamental_manager:
            return
        _sym = _sym or self.current_symbol
        _gen = self._fetch_generation if _gen is None else _gen

        try:
            start_date = self.start_date.date().toPyDate()
            end_date = self.end_date.date().toPyDate()

            ratings = await self.fundamental_manager.get_analyst_ratings(
                symbol=_sym,
                start_date=datetime.combine(start_date, datetime.min.time()),
                end_date=datetime.combine(end_date, datetime.min.time())
            )

            if _gen != self._fetch_generation or _sym != self.current_symbol:
                return
            if ratings and self._records_identity_bad(self._records_from(ratings), _sym):
                self._clear_ratings()
                self.error_occurred.emit("评级身份列冲突,已丢弃")
            elif ratings:
                self._rating_key=(_sym,str(start_date),str(end_date)); self.rating_cache[self._rating_key] = ratings
                while len(self.rating_cache) > 128:
                    self.rating_cache.pop(next(iter(self.rating_cache)))
                self._update_rating_table()
                self._update_rating_stats()

                logger.info(f"获取 {self.current_symbol} 评级数据成功")
            else:
                self._clear_ratings()
        except Exception as e:
            self._clear_ratings()
            logger.error(f"获取评级数据失败: {e}")


    @staticmethod
    def _records_from(data):
        """Normalize real backend payloads to list[dict]; unknown -> []."""
        if data is None:
            return []
        if hasattr(data, "to_dict"):
            try:
                return data.to_dict("records")
            except Exception:
                return []
        if isinstance(data, dict):
            for key in ("records", "data", "items", "statements", "ratings"):
                if isinstance(data.get(key), list):
                    return [r for r in data[key] if isinstance(r, dict)]
            # column-oriented dict of equal-length lists
            if data and all(isinstance(v, list) for v in data.values()):
                keys = list(data)
                return [dict(zip(keys, row)) for row in zip(*[data[k] for k in keys])]
            return [data] if data else []
        if isinstance(data, (list, tuple)):
            return [r if isinstance(r, dict) else getattr(r, "__dict__", {}) for r in data]
        return []

    def _filter_identity(self, records):
        out=[]
        for r in records[:500]:
            if not isinstance(r,dict): continue
            _ids=[r.get(k) for k in ('symbol','code','stock_code','ts_code') if k in r]
            _sm=__import__('core.symbol_identity',fromlist=['symbols_match']).symbols_match
            if not self.current_symbol or not _ids or any(v is None or isinstance(v,bool) or str(v).strip().lower() in ('','nan','none','<na>') or not _sm(str(v),str(self.current_symbol)) for v in _ids) or any(not _sm(str(a),str(b)) for i,a in enumerate(_ids) for b in _ids[i+1:]):
                continue
            out.append(r)
        return out
    @staticmethod
    def _pick(record, aliases):
        for a in aliases:
            if a in record and record[a] not in (None, ""):
                return record[a]
        return None

    def _update_financial_table(self):
        """只渲染后端真实财务记录；无可识别字段时空状态，绝不模拟填充。"""
        columns = ["报告期", "营业收入", "营业成本", "毛利润", "净利润", "每股收益"]
        self.financial_table.setColumnCount(len(columns))
        self.financial_table.setHorizontalHeaderLabels(columns)
        records = self._filter_identity(self._records_from(self.financial_data_cache.get(getattr(self,'_fin_key',None))))
        aliases = [
            ("report_period", "period", "date", "报告期", "日期"),
            ("revenue", "operating_revenue", "营业收入", "营收"),
            ("operating_cost", "cost", "营业成本"),
            ("gross_profit", "毛利润", "毛利"),
            ("net_profit", "净利润"),
            ("eps", "每股收益"),
        ]
        rows = []
        for r in records:
            vals = [self._pick(r, a) for a in aliases]
            if any(v is not None for v in vals[1:]):
                rows.append(vals)
        self.financial_table.setRowCount(len(rows))
        for row, vals in enumerate(rows):
            for col, v in enumerate(vals):
                item = QTableWidgetItem("—" if v is None else (f"{v:,.2f}" if isinstance(v, (int, float)) and col else str(v)))
                if col:
                    item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                self.financial_table.setItem(row, col, item)
        if not rows:
            self.financial_table.setRowCount(1)
            self.financial_table.setItem(0, 0, QTableWidgetItem("暂无真实财务数据（数据源未返回可识别字段）"))
        self.financial_table.resizeColumnsToContents()


    def _update_financial_chart(self):
        records = self._filter_identity(self._records_from(self.financial_data_cache.get(getattr(self,'_fin_key',None))))
        chart = []
        for r in records:
            row = {
                'period': self._pick(r, ("report_period", "period", "date", "报告期", "日期")) or "—",
                'revenue': self._pick(r, ("revenue", "operating_revenue", "营业收入")),
                'net_profit': self._pick(r, ("net_profit", "净利润")),
                'total_assets': self._pick(r, ("total_assets", "总资产")),
                'total_liabilities': self._pick(r, ("total_liabilities", "总负债")),
                'operating_cash_flow': self._pick(r, ("operating_cash_flow", "经营现金流")),
            }
            if any(isinstance(row[k], (int, float)) for k in row if k != 'period'):
                chart.append({k: (v if isinstance(v, (int, float)) and not isinstance(v,bool) else (v if k=='period' else float('nan'))) for k, v in row.items()})
        # 空列表让图表保持空状态，不喂模拟序列
        self.financial_chart.update_financial_data(chart)

    def _update_announcement_table(self):
        """更新公告表格"""
        if getattr(self,'_ann_key',None) not in self.announcement_cache:
            return

        announcements = self._filter_identity(list(self.announcement_cache[self._ann_key]))
        # 表格行号只对过滤后列表有效;详情必须同用此快照,不得按原始缓存取行防错票
        self._announcement_display = list(announcements)
        self._announcement_display_key = self._ann_key

        self.announcement_table.setRowCount(len(announcements))

        for row, announcement in enumerate(announcements):
            # 日期
            date_str = str(announcement.get('date') or '')[:10]  # 只显示日期部分
            self.announcement_table.setItem(row, 0, QTableWidgetItem(date_str))

            # 标题
            _t=str(announcement.get('title') or ''); title = _t[:50] + "..." if len(_t) > 50 else _t
            self.announcement_table.setItem(row, 1, QTableWidgetItem(title))

            # 类型
            category = str(announcement.get('parsed_category') or '其他')
            self.announcement_table.setItem(row, 2, QTableWidgetItem(category))

            # 重要性
            _imp=announcement.get('importance_rating')
            importance=_imp if isinstance(_imp,(int,float)) and not isinstance(_imp,bool) and _imp==_imp else None
            importance_text = "--" if importance is None else ("重大" if importance >= 8 else "重要" if importance >= 6 else "一般")
            importance_item = QTableWidgetItem(importance_text)

            # 根据重要性设置颜色
            if importance is not None and importance >= 8:
                importance_item.setForeground(QColor("#E74C3C"))
            elif importance is not None and importance >= 6:
                importance_item.setForeground(QColor("#F39C12"))
            else:
                importance_item.setForeground(QColor("#27AE60"))

            self.announcement_table.setItem(row, 3, importance_item)

            impact = str(announcement.get('impact') or "待分析")
            self.announcement_table.setItem(row, 4, QTableWidgetItem(impact))

        # 调整列宽
        self.announcement_table.resizeColumnsToContents()

    def _filter_announcements(self):
        self.error_occurred.emit("公告过滤未接入,当前显示全部公告")

    def _on_announcement_selected(self):
        """公告选择处理"""
        current_row = self.announcement_table.currentRow()

        if current_row >= 0 and getattr(self,'_ann_key',None) in self.announcement_cache:
            # 与表格同用过滤后列表(优先渲染快照,无快照时现算过滤),禁止原始缓存按行取
            announcements = getattr(self, '_announcement_display', None)
            if announcements is None or getattr(
                    self, '_announcement_display_key', None) != self._ann_key:
                announcements = self._filter_identity(
                    list(self.announcement_cache[self._ann_key]))

            if current_row < len(announcements):
                announcement = announcements[current_row]
                if not isinstance(announcement, dict):
                    return

                # 更新公告详情
                self.announcement_title.setText(str(announcement.get('title') or ''))

                # 更新关键信息
                extracted_info = announcement.get('extracted_info') or {}
                if not isinstance(extracted_info, dict):
                    extracted_info = {}
                self.key_info_labels['date'].setText(str(announcement.get('date') or '')[:10])
                self.key_info_labels['category'].setText(str(announcement.get('parsed_category') or ''))
                _imp = announcement.get('importance_rating')
                _imp_ok = (isinstance(_imp, (int, float)) and not isinstance(_imp, bool)
                           and _imp == _imp and abs(float(_imp)) != float('inf'))
                # 缺失/非法显 '--' 不编假零;真实 0 照显
                self.key_info_labels['importance'].setText(str(_imp) if _imp_ok else '--')
                _amt = extracted_info.get('amount')
                self.key_info_labels['amount'].setText('--' if _amt in (None, '') else str(_amt))
                self.key_info_labels['impact'].setText("待分析")

                # 更新公告内容
                _content = str(announcement.get('content') or '')
                content = _content[:1000] + "..." if len(_content) > 1000 else _content
                self.announcement_content.setText(content)

    def _perform_announcement_analysis(self):
        self.error_occurred.emit("公告智能分析未接入真实引擎,未生成结论")


    def _update_rating_table(self):
        """只渲染缓存中的真实评级；无数据空表。"""
        records = self._filter_identity(self._records_from(self.rating_cache.get(getattr(self,'_rating_key',None))))
        self.rating_table.setRowCount(len(records))
        for row, r in enumerate(records):
            vals = [
                self._pick(r, ("date", "rating_date", "日期")),
                self._pick(r, ("institution", "broker", "机构")),
                self._pick(r, ("analyst", "分析师")),
                self._pick(r, ("rating", "评级")),
                self._pick(r, ("target_price", "目标价")),
                self._pick(r, ("reason", "summary", "理由")),
            ]
            for col, v in enumerate(vals):
                text = "—" if v is None else (f"{v:.2f}" if col == 4 and isinstance(v, (int, float)) else str(v))
                item = QTableWidgetItem(text)
                if col == 4:
                    item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                self.rating_table.setItem(row, col, item)
        self.rating_table.resizeColumnsToContents()


    def _update_rating_stats(self):
        records = self._filter_identity(self._records_from(self.rating_cache.get(getattr(self,'_rating_key',None))))
        if not records:
            for label in self.rating_stats_labels.values():
                label.setText("—")
            return
        ratings = [str(self._pick(r, ("rating", "评级")) or "") for r in records]
        import math as _m
        targets = [float(v) for v in (self._pick(r, ("target_price", "目标价")) for r in records)
                   if isinstance(v, (int, float)) and not isinstance(v,bool) and _m.isfinite(float(v)) and float(v)>0]
        self.rating_stats_labels['buy_count'].setText(str(sum(("买入" in x and "不买入" not in x) or "增持" in x for x in ratings)))
        self.rating_stats_labels['hold_count'].setText(str(sum("持有" in x or "中性" in x for x in ratings)))
        self.rating_stats_labels['sell_count'].setText(str(sum("卖出" in x or "减持" in x for x in ratings)))
        self.rating_stats_labels['avg_target_price'].setText(f"{sum(targets)/len(targets):.2f}" if targets else "—")
        self.rating_stats_labels['max_target_price'].setText(f"{max(targets):.2f}" if targets else "—")
        self.rating_stats_labels['min_target_price'].setText(f"{min(targets):.2f}" if targets else "—")

    def _perform_comprehensive_analysis(self):
        """执行综合分析"""
        if not self.current_symbol:
            self.error_occurred.emit("请先选择股票代码")
            return

        try:
            # 执行综合分析
            analysis_result = self._calculate_comprehensive_analysis()

            self._update_analysis_results(analysis_result)
            if not analysis_result.get('available'):
                self.error_occurred.emit("综合基本面分析未接入真实引擎，未生成评分或投资建议")
                return
            self.analysis_completed.emit(analysis_result)

            logger.info(f"完成 {self.current_symbol} 的综合基本面分析")

        except Exception as e:
            self.error_occurred.emit(f"综合分析失败: {str(e)}")
            logger.error(f"综合分析失败: {e}")


    def _calculate_comprehensive_analysis(self) -> Dict[str, Any]:
        """无真实综合分析引擎接入：明示不可用，不编造评分/买入建议。"""
        return {
            'symbol': self.current_symbol,
            'timestamp': datetime.now(),
            'available': False,
            'overall_score': None,
            'investment_advice': '数据不足，未生成建议',
            'financial_health': {}, 'growth_analysis': {},
            'valuation_analysis': {}, 'risk_analysis': {},
        }

    def _update_analysis_results(self, analysis_result: Dict[str, Any]):
        """更新分析结果显示"""
        # 更新综合评分
        overall_score = analysis_result.get('overall_score')
        self.overall_score_label.setText("—" if overall_score is None else f"{overall_score}")
        if overall_score is None:
            self.investment_advice_label.setText(analysis_result.get('investment_advice', '数据不足，未生成建议'))
            for labels in (self.health_indicators, self.growth_indicators,
                           self.valuation_indicators, self.risk_indicators):
                for label in labels.values():
                    label.setText("—")
            self.health_score_progress.setValue(0); self.health_score_progress.setFormat('未评估')
            self.growth_score_progress.setValue(0); self.growth_score_progress.setFormat('未评估')
            self.valuation_level_label.setText("--"); self.risk_level_label.setText("--")
            return

        # 根据评分设置颜色
        if overall_score >= 80:
            self.overall_score_label.setStyleSheet("color: #27AE60; border: 2px solid #27AE60; border-radius: 10px; padding: 10px;")
        elif overall_score >= 60:
            self.overall_score_label.setStyleSheet("color: #F39C12; border: 2px solid #F39C12; border-radius: 10px; padding: 10px;")
        else:
            self.overall_score_label.setStyleSheet("color: #E74C3C; border: 2px solid #E74C3C; border-radius: 10px; padding: 10px;")

        # 更新投资建议
        investment_advice = analysis_result.get('investment_advice', '--')
        self.investment_advice_label.setText(investment_advice)

        if investment_advice == '买入':
            self.investment_advice_label.setStyleSheet("color: #E74C3C; font-weight: bold;")
        elif investment_advice == '持有':
            self.investment_advice_label.setStyleSheet("color: #F39C12; font-weight: bold;")
        else:
            self.investment_advice_label.setStyleSheet("color: #27AE60; font-weight: bold;")

        # 更新财务健康度
        financial_health = analysis_result.get('financial_health', {})
        for key, value in financial_health.items():
            if key == 'score':
                self.health_score_progress.setFormat('%p%'); self.health_score_progress.setValue(value)
            elif key in self.health_indicators:
                if isinstance(value, (int, float)):
                    self.health_indicators[key].setText(f"{value:.2f}")
                else:
                    self.health_indicators[key].setText(str(value))

        # 更新成长性分析
        growth_analysis = analysis_result.get('growth_analysis', {})
        for key, value in growth_analysis.items():
            if key == 'score':
                self.growth_score_progress.setFormat('%p%'); self.growth_score_progress.setValue(value)
            elif key in self.growth_indicators:
                if isinstance(value, (int, float)):
                    self.growth_indicators[key].setText(f"{value:.2f}%")
                else:
                    self.growth_indicators[key].setText(str(value))

        # 更新估值分析
        valuation_analysis = analysis_result.get('valuation_analysis', {})
        for key, value in valuation_analysis.items():
            if key == 'level':
                self.valuation_level_label.setText(str(value))
            elif key in self.valuation_indicators:
                if isinstance(value, (int, float)):
                    self.valuation_indicators[key].setText(f"{value:.2f}")
                else:
                    self.valuation_indicators[key].setText(str(value))

        # 更新风险分析
        risk_analysis = analysis_result.get('risk_analysis', {})
        for key, value in risk_analysis.items():
            if key == 'level':
                self.risk_level_label.setText(str(value))
                # 根据风险等级设置颜色
                if value == '低':
                    self.risk_level_label.setStyleSheet("color: #27AE60; font-weight: bold;")
                elif value == '中等':
                    self.risk_level_label.setStyleSheet("color: #F39C12; font-weight: bold;")
                else:
                    self.risk_level_label.setStyleSheet("color: #E74C3C; font-weight: bold;")
            elif key in self.risk_indicators:
                self.risk_indicators[key].setText(str(value))

    def _export_financial_data(self):
        self.error_occurred.emit("财务数据导出未接入,未生成文件")

    def _clear_all_data(self):
        """清空所有数据"""
        # 清空数据缓存
        self.financial_data_cache.clear()
        self.announcement_cache.clear()
        self.rating_cache.clear()
        self.analysis_results.clear()

        # 清空表格
        self.financial_table.setRowCount(0)
        self.announcement_table.setRowCount(0)
        self.rating_table.setRowCount(0)

        # 重置分析结果
        self.overall_score_label.setText("--")
        self.investment_advice_label.setText("--")

        # 重置各项指标
        for label in self.health_indicators.values():
            label.setText("--")
        for label in self.growth_indicators.values():
            label.setText("--")
        for label in self.valuation_indicators.values():
            label.setText("--")
        for label in self.risk_indicators.values():
            label.setText("--")
        for label in self.rating_stats_labels.values():
            label.setText("--")
        for label in self.key_info_labels.values():
            label.setText("--")

        # 重置进度条
        self.health_score_progress.setValue(0); self.health_score_progress.setFormat('未评估')
        self.growth_score_progress.setValue(0); self.growth_score_progress.setFormat('未评估')

        # 清空公告详情
        self.announcement_title.setText("选择公告查看详情")
        self.announcement_content.clear()
        try: self.financial_chart.update_financial_data([])
        except Exception: pass
        self.valuation_level_label.setText("--"); self.risk_level_label.setText("--")

    def set_symbol(self, symbol: str):
        """设置当前股票代码"""
        self.symbol_combo.setCurrentText(symbol)

    def get_current_symbol(self) -> str:
        """获取当前股票代码"""
        return self.current_symbol

    def get_analysis_results(self) -> Dict[str, Any]:
        """获取分析结果"""
        import copy as _c; return _c.deepcopy(self.analysis_results)
