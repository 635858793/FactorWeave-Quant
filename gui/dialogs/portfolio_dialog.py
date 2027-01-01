#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
投资组合管理对话框

提供完整的投资组合管理功能，包括持仓管理、收益分析、风险评估等
"""

from loguru import logger
import sys
import os
import traceback
from typing import Dict, Any, List, Optional
from datetime import datetime, timedelta
from PyQt5.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QGridLayout,
    QTabWidget, QLabel, QLineEdit, QTextEdit, QTableWidget,
    QTableWidgetItem, QPushButton, QComboBox, QDateEdit,
    QFrame, QSplitter, QScrollArea, QGroupBox,
    QProgressBar, QMessageBox, QHeaderView, QSpinBox,
    QDoubleSpinBox, QCheckBox, QWidget, QInputDialog
)
from PyQt5.QtCore import Qt, pyqtSignal, QThread, QDate, QTimer
from PyQt5.QtGui import QFont, QPixmap, QPalette

from gui.dialogs.base_dialog import BaseDialog


class PortfolioService:
    """投资组合服务（桩类，待后续实现）"""

    def __init__(self):
        pass


class PortfolioAnalyzer:
    """投资组合分析器（桩类，待后续实现）"""

    def __init__(self):
        pass


class PortfolioDialog(BaseDialog):
    """投资组合管理对话框"""
    
    portfolio_changed = pyqtSignal(str)
    stock_selected = pyqtSignal(str)

    def __init__(self, parent=None):
        """
        初始化投资组合管理对话框
        
        Args:
            parent: 父窗口
        """
        super().__init__(
            parent,
            title="投资组合管理",
            min_size=(1000, 700),
            size=(1100, 800),
            settings_key="PortfolioDialog"
        )
        
        self.logger = logger
        self.portfolio_service = PortfolioService()
        self.portfolio_analyzer = PortfolioAnalyzer()
        self.current_portfolio = None
        self.selected_holdings = []
        self.update_timer = QTimer(self)
        
        self.init_ui()
        for _n in ("new_portfolio_btn","import_btn","export_btn","add_holding_btn",
                   "edit_holding_btn","remove_holding_btn","update_prices_btn",
                   "add_transaction_btn","edit_transaction_btn","remove_transaction_btn","save_btn"):
            _b = getattr(self, _n, None)
            if _b is not None:
                _b.setEnabled(False)
                _b.setToolTip("未接入后端，已禁用（演示页）")
        self._connect_signals()
        self.load_portfolios()
        self._start_auto_refresh()

    def _connect_signals(self):
        """连接信号"""
        pass

    def _start_auto_refresh(self):
        """启动自动刷新"""
        pass

    def init_ui(self):
        """初始化用户界面"""
        try:
            # 主布局
            main_layout = QVBoxLayout(self)
            main_layout.setContentsMargins(10, 10, 10, 10)

            banner = QLabel("⚠ 演示/未接入后端：组合服务为桩实现，无真实持仓数据，保存与编辑已禁用。")
            banner.setWordWrap(True)
            main_layout.addWidget(banner)
            self.create_toolbar()
            main_layout.addWidget(self.toolbar_frame)

            # 创建内容区域
            content_splitter = QSplitter(Qt.Horizontal)

            # 左侧组合列表
            self.create_portfolio_list()
            content_splitter.addWidget(self.portfolio_frame)

            # 右侧详情区域
            self.create_detail_area()
            content_splitter.addWidget(self.detail_widget)

            # 设置分割比例
            content_splitter.setSizes([300, 900])
            main_layout.addWidget(content_splitter)

            # 创建底部按钮
            self.create_buttons()
            main_layout.addWidget(self.button_frame)

        except Exception as e:
            self.logger.error(f"初始化UI失败: {e}")
            self.logger.error(traceback.format_exc())

    def create_toolbar(self):
        """创建工具栏"""
        try:
            self.toolbar_frame = QFrame()
            self.toolbar_frame.setFrameStyle(QFrame.StyledPanel)
            self.toolbar_frame.setMaximumHeight(50)

            layout = QHBoxLayout(self.toolbar_frame)
            layout.setContentsMargins(10, 5, 10, 5)

            # 新建组合按钮
            self.new_portfolio_btn = QPushButton("新建组合")
            self.new_portfolio_btn.clicked.connect(self.create_new_portfolio)
            layout.addWidget(self.new_portfolio_btn)

            # 导入组合按钮
            self.import_btn = QPushButton("导入组合")
            self.import_btn.clicked.connect(self.import_portfolio)
            layout.addWidget(self.import_btn)

            # 导出组合按钮
            self.export_btn = QPushButton("导出组合")
            self.export_btn.clicked.connect(self.export_portfolio)
            layout.addWidget(self.export_btn)

            layout.addStretch()

            # 刷新按钮
            self.refresh_btn = QPushButton("刷新")
            self.refresh_btn.clicked.connect(self.refresh_data)
            layout.addWidget(self.refresh_btn)

        except Exception as e:
            self.logger.error(f"创建工具栏失败: {e}")

    def create_portfolio_list(self):
        """创建组合列表"""
        try:
            self.portfolio_frame = QFrame()
            self.portfolio_frame.setFrameStyle(QFrame.StyledPanel)

            layout = QVBoxLayout(self.portfolio_frame)
            layout.setContentsMargins(5, 5, 5, 5)

            # 标题
            title_label = QLabel("投资组合")
            title_label.setStyleSheet(
                "font-size: 14px; font-weight: bold; color: #333;")
            layout.addWidget(title_label)

            # 组合列表
            self.portfolio_list = QTableWidget()
            self.portfolio_list.setColumnCount(3)
            self.portfolio_list.setHorizontalHeaderLabels(
                ['组合名称', '总市值', '收益率'])

            # 设置表格样式
            header = self.portfolio_list.horizontalHeader()
            header.setSectionResizeMode(0, QHeaderView.Stretch)
            header.setSectionResizeMode(1, QHeaderView.ResizeToContents)
            header.setSectionResizeMode(2, QHeaderView.ResizeToContents)

            self.portfolio_list.setSelectionBehavior(QTableWidget.SelectRows)
            self.portfolio_list.itemSelectionChanged.connect(
                self.on_portfolio_selected)

            layout.addWidget(self.portfolio_list)

        except Exception as e:
            self.logger.error(f"创建组合列表失败: {e}")

    def create_detail_area(self):
        """创建详情区域"""
        try:
            self.detail_widget = QTabWidget()

            # 持仓明细标签页
            self.create_holdings_tab()
            self.detail_widget.addTab(self.holdings_tab, "持仓明细")

            # 收益分析标签页
            self.create_performance_tab()
            self.detail_widget.addTab(self.performance_tab, "收益分析")

            # 风险分析标签页
            self.create_risk_tab()
            self.detail_widget.addTab(self.risk_tab, "风险分析")

            # 交易记录标签页
            self.create_transactions_tab()
            self.detail_widget.addTab(self.transactions_tab, "交易记录")

        except Exception as e:
            self.logger.error(f"创建详情区域失败: {e}")

    def create_holdings_tab(self):
        """创建持仓明细标签页"""
        try:
            self.holdings_tab = QWidget()
            layout = QVBoxLayout(self.holdings_tab)

            # 操作按钮
            btn_layout = QHBoxLayout()

            self.add_holding_btn = QPushButton("添加持仓")
            self.add_holding_btn.clicked.connect(self.add_holding)
            btn_layout.addWidget(self.add_holding_btn)

            self.edit_holding_btn = QPushButton("编辑持仓")
            self.edit_holding_btn.clicked.connect(self.edit_holding)
            btn_layout.addWidget(self.edit_holding_btn)

            self.remove_holding_btn = QPushButton("删除持仓")
            self.remove_holding_btn.clicked.connect(self.remove_holding)
            btn_layout.addWidget(self.remove_holding_btn)

            btn_layout.addStretch()

            self.update_prices_btn = QPushButton("更新价格")
            self.update_prices_btn.clicked.connect(self.update_prices)
            btn_layout.addWidget(self.update_prices_btn)

            layout.addLayout(btn_layout)

            # 持仓表格
            self.holdings_table = QTableWidget()
            self.holdings_table.setColumnCount(10)
            self.holdings_table.setHorizontalHeaderLabels([
                '股票代码', '股票名称', '持仓数量', '成本价格', '当前价格',
                '市值', '成本', '盈亏', '盈亏率', '权重'
            ])

            # 设置表格样式
            header = self.holdings_table.horizontalHeader()
            header.setSectionResizeMode(QHeaderView.ResizeToContents)

            self.holdings_table.setSelectionBehavior(QTableWidget.SelectRows)
            self.holdings_table.itemDoubleClicked.connect(
                self.on_holding_double_clicked)

            layout.addWidget(self.holdings_table)

            # 汇总信息
            summary_frame = QFrame()
            summary_frame.setFrameStyle(QFrame.StyledPanel)
            summary_frame.setMaximumHeight(80)

            summary_layout = QGridLayout(summary_frame)

            # 汇总标签
            self.total_value_label = QLabel("总市值: --")
            self.total_cost_label = QLabel("总成本: --")
            self.total_profit_label = QLabel("总盈亏: --")
            self.total_return_label = QLabel("总收益率: --")

            summary_layout.addWidget(self.total_value_label, 0, 0)
            summary_layout.addWidget(self.total_cost_label, 0, 1)
            summary_layout.addWidget(self.total_profit_label, 1, 0)
            summary_layout.addWidget(self.total_return_label, 1, 1)

            layout.addWidget(summary_frame)

        except Exception as e:
            self.logger.error(f"创建持仓明细标签页失败: {e}")

    def create_performance_tab(self):
        """创建收益分析标签页"""
        try:
            self.performance_tab = QWidget()
            layout = QVBoxLayout(self.performance_tab)

            # 性能指标
            metrics_group = QGroupBox("性能指标")
            metrics_layout = QGridLayout(metrics_group)

            self.performance_labels = {}
            metrics = [
                ('总收益率', 'total_return'),
                ('年化收益率', 'annual_return'),
                ('最大回撤', 'max_drawdown'),
                ('夏普比率', 'sharpe_ratio'),
                ('波动率', 'volatility'),
                ('胜率', 'win_rate')
            ]

            for i, (name, key) in enumerate(metrics):
                label = QLabel(f"{name}:")
                value_label = QLabel("--")
                value_label.setStyleSheet("font-weight: bold; color: #333;")

                metrics_layout.addWidget(label, i // 2, (i % 2) * 2)
                metrics_layout.addWidget(value_label, i // 2, (i % 2) * 2 + 1)

                self.performance_labels[key] = value_label

            layout.addWidget(metrics_group)

            # 收益图表区域（占位）
            chart_group = QGroupBox("收益曲线")
            chart_layout = QVBoxLayout(chart_group)

            self.performance_chart_label = QLabel("收益曲线图表区域")
            self.performance_chart_label.setAlignment(Qt.AlignCenter)
            self.performance_chart_label.setStyleSheet(
                "border: 1px dashed #ccc; min-height: 300px;")
            chart_layout.addWidget(self.performance_chart_label)

            layout.addWidget(chart_group)

        except Exception as e:
            self.logger.error(f"创建收益分析标签页失败: {e}")

    def create_risk_tab(self):
        """创建风险分析标签页"""
        try:
            self.risk_tab = QWidget()
            layout = QVBoxLayout(self.risk_tab)

            # 风险指标
            risk_group = QGroupBox("风险指标")
            risk_layout = QGridLayout(risk_group)

            self.risk_labels = {}
            risk_metrics = [
                ('VaR(95%)', 'var_95'),
                ('CVaR(95%)', 'cvar_95'),
                ('Beta系数', 'beta'),
                ('相关系数', 'correlation'),
                ('跟踪误差', 'tracking_error'),
                ('信息比率', 'information_ratio')
            ]

            for i, (name, key) in enumerate(risk_metrics):
                label = QLabel(f"{name}:")
                value_label = QLabel("--")
                value_label.setStyleSheet("font-weight: bold; color: #333;")

                risk_layout.addWidget(label, i // 2, (i % 2) * 2)
                risk_layout.addWidget(value_label, i // 2, (i % 2) * 2 + 1)

                self.risk_labels[key] = value_label

            layout.addWidget(risk_group)

            # 行业分布
            sector_group = QGroupBox("行业分布")
            sector_layout = QVBoxLayout(sector_group)

            self.sector_table = QTableWidget()
            self.sector_table.setColumnCount(3)
            self.sector_table.setHorizontalHeaderLabels(['行业', '权重', '收益贡献'])

            header = self.sector_table.horizontalHeader()
            header.setSectionResizeMode(QHeaderView.Stretch)

            sector_layout.addWidget(self.sector_table)
            layout.addWidget(sector_group)

        except Exception as e:
            self.logger.error(f"创建风险分析标签页失败: {e}")

    def create_transactions_tab(self):
        """创建交易记录标签页"""
        try:
            self.transactions_tab = QWidget()
            layout = QVBoxLayout(self.transactions_tab)

            # 操作按钮
            btn_layout = QHBoxLayout()

            self.add_transaction_btn = QPushButton("添加交易")
            self.add_transaction_btn.clicked.connect(self.add_transaction)
            btn_layout.addWidget(self.add_transaction_btn)

            self.edit_transaction_btn = QPushButton("编辑交易")
            self.edit_transaction_btn.clicked.connect(self.edit_transaction)
            btn_layout.addWidget(self.edit_transaction_btn)

            self.remove_transaction_btn = QPushButton("删除交易")
            self.remove_transaction_btn.clicked.connect(
                self.remove_transaction)
            btn_layout.addWidget(self.remove_transaction_btn)

            btn_layout.addStretch()

            layout.addLayout(btn_layout)

            # 交易记录表格
            self.transactions_table = QTableWidget()
            self.transactions_table.setColumnCount(8)
            self.transactions_table.setHorizontalHeaderLabels([
                '日期', '股票代码', '股票名称', '交易类型', '数量', '价格', '金额', '备注'
            ])

            # 设置表格样式
            header = self.transactions_table.horizontalHeader()
            header.setSectionResizeMode(QHeaderView.ResizeToContents)

            self.transactions_table.setSelectionBehavior(
                QTableWidget.SelectRows)

            layout.addWidget(self.transactions_table)

        except Exception as e:
            self.logger.error(f"创建交易记录标签页失败: {e}")

    def create_buttons(self):
        """创建底部按钮"""
        try:
            self.button_frame = QFrame()
            layout = QHBoxLayout(self.button_frame)
            layout.setContentsMargins(10, 5, 10, 5)

            # 保存按钮
            self.save_btn = QPushButton("保存")
            self.save_btn.clicked.connect(self.save_portfolio)
            layout.addWidget(self.save_btn)

            layout.addStretch()

            # 关闭按钮
            self.close_btn = QPushButton("关闭")
            self.close_btn.clicked.connect(self.close)
            layout.addWidget(self.close_btn)

        except Exception as e:
            self.logger.error(f"创建底部按钮失败: {e}")


    def load_portfolios(self):
        """后端未接入：空状态，不再编造默认组合/持仓。"""
        self.portfolios = {}
        self.current_portfolio = None
        self.update_portfolio_list()

    def update_portfolio_list(self):
        """更新组合列表显示"""
        try:
            self.portfolio_list.setRowCount(len(self.portfolios))

            for i, (name, portfolio) in enumerate(self.portfolios.items()):
                self.portfolio_list.setItem(i, 0, QTableWidgetItem(name))
                _tv = portfolio.get('total_value')
                self.portfolio_list.setItem(i, 1, QTableWidgetItem(
                    f"{_tv:,.2f}" if isinstance(_tv, (int, float)) else "未评估"))

                total_return = portfolio.get('total_return')
                return_text = f"{total_return * 100:.2f}%" if isinstance(total_return, (int, float)) else "未评估"
                return_item = QTableWidgetItem(return_text)

                # 设置颜色
                if isinstance(total_return, (int, float)) and total_return > 0:
                    return_item.setBackground(Qt.red)
                elif isinstance(total_return, (int, float)) and total_return < 0:
                    return_item.setBackground(Qt.green)

                self.portfolio_list.setItem(i, 2, return_item)

        except Exception as e:
            self.logger.error(f"更新组合列表失败: {e}")

    def on_portfolio_selected(self):
        """组合选择事件"""
        try:
            current_row = self.portfolio_list.currentRow()
            if current_row >= 0:
                portfolio_name = self.portfolio_list.item(
                    current_row, 0).text()
                self.current_portfolio = self.portfolios.get(portfolio_name)

                if self.current_portfolio:
                    self.update_holdings_display()
                    self.update_performance_display()
                    self.update_risk_display()
                    self.update_transactions_display()

        except Exception as e:
            self.logger.error(f"处理组合选择失败: {e}")

    def update_holdings_display(self):
        """更新持仓显示"""
        try:
            if not self.current_portfolio:
                return

            holdings = self.current_portfolio.get('holdings', [])
            self.holdings_table.setRowCount(len(holdings))

            # 缺价持仓不按0估值冒充全损:汇总只含已评估并明示未评估数
            def _priced(h):
                _p = h.get('current_price')
                return isinstance(_p,(int,float)) and not isinstance(_p,bool) and _p == _p and abs(_p)!=float('inf') and _p > 0
            def _costed(h):
                _c = h.get('cost_price'); _q = h.get('quantity')
                return (isinstance(_c,(int,float)) and not isinstance(_c,bool)
                        and _c == _c and abs(_c) != float('inf') and _c > 0
                        and isinstance(_q,(int,float)) and not isinstance(_q,bool)
                        and _q == _q and abs(_q) != float('inf'))
            _unpriced = sum(1 for h in holdings if not _priced(h) or not _costed(h))
            total_value = sum(h['quantity'] * h['current_price'] for h in holdings if _priced(h) and _costed(h))
            total_cost = 0
            _acc_value = 0

            for i, holding in enumerate(holdings):
                code = holding.get('code', '')
                name = holding.get('name', '')
                quantity = holding.get('quantity')
                cost_price = holding.get('cost_price')
                current_price = holding.get('current_price')
                _ok = _priced(holding) and _costed(holding)
                market_value = quantity * current_price if _ok else None
                cost_value = quantity * cost_price if _costed(holding) else None
                profit = (market_value - cost_value) if _ok else None
                profit_rate = (profit / cost_value * 100) if (_ok and cost_value > 0) else None

                _acc_value += market_value or 0
                if _ok:
                    total_cost += cost_value  # 汇总同口径:只含已评估持仓

                self.holdings_table.setItem(i, 0, QTableWidgetItem(code))
                self.holdings_table.setItem(i, 1, QTableWidgetItem(name))
                self.holdings_table.setItem(
                    i, 2, QTableWidgetItem(str(quantity) if quantity is not None else "--"))
                self.holdings_table.setItem(
                    i, 3, QTableWidgetItem(f"{cost_price:.2f}" if _costed(holding) else "--"))
                self.holdings_table.setItem(
                    i, 4, QTableWidgetItem(f"{current_price:.2f}" if _ok else "--"))
                self.holdings_table.setItem(
                    i, 5, QTableWidgetItem(f"{market_value:.2f}" if _ok else "--"))
                self.holdings_table.setItem(
                    i, 6, QTableWidgetItem(f"{cost_value:.2f}" if cost_value is not None else "--"))
                self.holdings_table.setItem(
                    i, 7, QTableWidgetItem(f"{profit:.2f}" if _ok else "--"))
                self.holdings_table.setItem(
                    i, 8, QTableWidgetItem(f"{profit_rate:.2f}%" if profit_rate is not None else "--"))

                weight = (market_value / total_value * 100) if (_ok and total_value > 0) else None
                self.holdings_table.setItem(
                    i, 9, QTableWidgetItem(f"{weight:.2f}%" if weight is not None else "--"))

            # 更新汇总信息
            total_profit = total_value - total_cost
            total_return = (total_profit / total_cost *
                            100) if total_cost > 0 else None

            self.total_value_label.setText(f"总市值: {total_value:,.2f}" + (f"（{_unpriced}只缺价未评估）" if _unpriced else ""))
            self.total_cost_label.setText(f"总成本: {total_cost:,.2f}")
            self.total_profit_label.setText(f"总盈亏: {total_profit:,.2f}" + ("（不含缺价）" if _unpriced else ""))
            self.total_return_label.setText(
                f"总收益率: {total_return:.2f}%" if total_return is not None else "总收益率: --")

        except Exception as e:
            self.logger.error(f"更新持仓显示失败: {e}")


    def update_performance_display(self):
        for label in getattr(self, 'performance_labels', {}).values():
            label.setText("—")


    def update_risk_display(self):
        for label in getattr(self, 'risk_labels', {}).values():
            label.setText("—")
        if hasattr(self, 'sector_table'):
            self.sector_table.setRowCount(0)


    def update_transactions_display(self):
        if hasattr(self, 'transactions_table'):
            self.transactions_table.setRowCount(0)


    def create_new_portfolio(self):
        QMessageBox.warning(self, "不可用", "组合后端未接入（演示页），不能新建组合。")

    def add_holding(self):
        """添加持仓"""
        try:
            if not self.current_portfolio:
                QMessageBox.warning(self, "警告", "请先选择一个组合！")
                return

            # 这里应该打开添加持仓对话框
            QMessageBox.information(self, "提示", "添加持仓功能待实现")

        except Exception as e:
            self.logger.error(f"添加持仓失败: {e}")

    def edit_holding(self):
        """编辑持仓"""
        try:
            current_row = self.holdings_table.currentRow()
            if current_row < 0:
                QMessageBox.warning(self, "警告", "请先选择一个持仓！")
                return

            QMessageBox.information(self, "提示", "编辑持仓功能待实现")

        except Exception as e:
            self.logger.error(f"编辑持仓失败: {e}")

    def remove_holding(self):
        """删除持仓"""
        try:
            current_row = self.holdings_table.currentRow()
            if current_row < 0:
                QMessageBox.warning(self, "警告", "请先选择一个持仓！")
                return

            reply = QMessageBox.question(self, "确认", "确定要删除选中的持仓吗？")
            if reply == QMessageBox.Yes:
                # 删除持仓逻辑
                QMessageBox.information(self, "提示", "删除持仓功能待实现")

        except Exception as e:
            self.logger.error(f"删除持仓失败: {e}")

    def add_transaction(self):
        """添加交易记录"""
        try:
            if not self.current_portfolio:
                QMessageBox.warning(self, "警告", "请先选择一个组合！")
                return

            QMessageBox.information(self, "提示", "添加交易功能待实现")

        except Exception as e:
            self.logger.error(f"添加交易失败: {e}")

    def edit_transaction(self):
        """编辑交易记录"""
        try:
            current_row = self.transactions_table.currentRow()
            if current_row < 0:
                QMessageBox.warning(self, "警告", "请先选择一个交易记录！")
                return

            QMessageBox.information(self, "提示", "编辑交易功能待实现")

        except Exception as e:
            self.logger.error(f"编辑交易失败: {e}")

    def remove_transaction(self):
        """删除交易记录"""
        try:
            current_row = self.transactions_table.currentRow()
            if current_row < 0:
                QMessageBox.warning(self, "警告", "请先选择一个交易记录！")
                return

            reply = QMessageBox.question(self, "确认", "确定要删除选中的交易记录吗？")
            if reply == QMessageBox.Yes:
                QMessageBox.information(self, "提示", "删除交易功能待实现")

        except Exception as e:
            self.logger.error(f"删除交易失败: {e}")

    def update_prices(self):
        """更新价格"""
        try:
            QMessageBox.information(self, "提示", "更新价格功能待实现")

        except Exception as e:
            self.logger.error(f"更新价格失败: {e}")

    def import_portfolio(self):
        """导入组合"""
        try:
            QMessageBox.information(self, "提示", "导入组合功能待实现")

        except Exception as e:
            self.logger.error(f"导入组合失败: {e}")

    def export_portfolio(self):
        """导出组合"""
        try:
            QMessageBox.information(self, "提示", "导出组合功能待实现")

        except Exception as e:
            self.logger.error(f"导出组合失败: {e}")

    def refresh_data(self):
        """刷新数据"""
        try:
            self.load_portfolios()
            if self.current_portfolio:
                self.update_holdings_display()
                self.update_performance_display()
                self.update_risk_display()
                self.update_transactions_display()

        except Exception as e:
            self.logger.error(f"刷新数据失败: {e}")


    def save_portfolio(self):
        QMessageBox.warning(self, "不可用", "组合后端未接入，未保存任何数据。")

    def on_holding_double_clicked(self, item):
        """持仓双击事件"""
        try:
            row = item.row()
            code_item = self.holdings_table.item(row, 0)
            if code_item:
                stock_code = code_item.text()
                self.stock_selected.emit(stock_code)

        except Exception as e:
            self.logger.error(f"处理持仓双击失败: {e}")

if __name__ == "__main__":
    from PyQt5.QtWidgets import QApplication

    app = QApplication(sys.argv)

    # 测试对话框
    dialog = PortfolioDialog()
    dialog.show()

    sys.exit(app.exec_())
