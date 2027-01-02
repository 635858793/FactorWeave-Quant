#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
订单簿组件
提供专业的订单簿深度数据可视化和分析功能
"""

import math
from datetime import datetime, timedelta
from typing import Dict, Any, List, Optional, Tuple
from PyQt5.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QTableWidget, QTableWidgetItem,
    QFrame, QPushButton, QComboBox, QSpinBox, QCheckBox, QSlider,
    QGroupBox, QGridLayout, QProgressBar, QSplitter
)
from PyQt5.QtCore import Qt, QTimer, pyqtSignal, pyqtSlot
from PyQt5.QtGui import QFont, QColor, QPalette, QPainter, QBrush, QPen
import matplotlib.pyplot as plt
from matplotlib.backends.backend_qt5agg import FigureCanvasQTAgg as FigureCanvas
from matplotlib.figure import Figure
import numpy as np
from loguru import logger

from core.events.event_bus import EventBus, OrderBookEvent
from core.utils.mpl_blit import BlitEngine


_MAX_BOOK_LEVELS = 10000  # 单侧档数封顶(iter221B),超限整侧未评估


def _norm_levels(levels, reverse=False):
    """盘口归一化:任一档坏(非dict/bool/字符串/NaN/inf/价<=0/量<0)整侧None未评估;
    合法档按价排序(bids降/asks升)并合并同价量,合并溢出inf整侧None;
    档数超封顶整侧None不无上限物化/排序。空表返[]。"""
    if levels is None:
        return []
    if not isinstance(levels, (list, tuple)):
        return None
    if len(levels) > _MAX_BOOK_LEVELS:
        logger.warning(f"盘口档数{len(levels)}超封顶{_MAX_BOOK_LEVELS},整侧未评估")
        return None
    _merged = {}
    for _lv in levels:
        if not isinstance(_lv, dict):
            return None
        _p, _v = _lv.get('price'), _lv.get('volume')
        for _x in (_p, _v):
            if isinstance(_x, bool) or not isinstance(_x, (int, float)) or not math.isfinite(_x):
                return None
        if _p <= 0 or _v < 0:
            return None
        _sum = _merged.get(float(_p), 0.0) + float(_v)
        if not math.isfinite(_sum):
            return None  # 同价量求和溢出,不显inf
        _merged[float(_p)] = _sum
    if _merged and not math.isfinite(sum(_merged.values())):
        return None  # 全侧累计量溢出
    return [{'price': _p, 'volume': _merged[_p]}
            for _p in sorted(_merged, reverse=reverse)]


def _norm_book(data):
    """(bids, asks) 归一化;任一侧坏或交叉(best_ask<best_bid)返(None,None)。"""
    if not isinstance(data, dict):
        return None, None
    _b = _norm_levels(data.get('bids', []), reverse=True)
    _a = _norm_levels(data.get('asks', []), reverse=False)
    if _b is None or _a is None:
        return None, None
    if _b and _a and _a[0]['price'] < _b[0]['price']:
        return None, None  # 交叉盘口坏数据,价差显--
    return _b, _a


class OrderBookDepthChart(FigureCanvas):
    """订单簿深度图表"""

    def __init__(self, parent=None, width=5, height=4, dpi=100):
        self.fig = Figure(figsize=(width, height), dpi=dpi, facecolor='white')
        super().__init__(self.fig)
        self.setParent(parent)

        # 创建子图
        self.ax = self.fig.add_subplot(111)
        self.ax.set_facecolor('#FAFAFA')

        # 初始化数据
        self.bid_prices = []
        self.bid_volumes = []
        self.ask_prices = []
        self.ask_volumes = []

        self.setup_chart()

        # R267 blit：订单簿逐快照高频刷新，blit 局部重绘避免每帧全画布 draw + 刻度重算
        self._blit = BlitEngine(self, bbox_getter=lambda: self.ax.bbox,
                                log_tag='[DepthChart]')
        self._depth_artists = []  # 动态层 artist 引用（fill_between/plot/legend）

    def setup_chart(self):
        """设置图表样式"""
        self.ax.set_title('订单簿深度图', fontsize=10, fontweight='bold')
        self.ax.set_xlabel('价格', fontsize=8)
        self.ax.set_ylabel('累计数量', fontsize=8)
        self.ax.grid(True, alpha=0.3)
        self.ax.tick_params(axis='both', rotation=0, labelsize=8)

        # 设置中文字体
        plt.rcParams['font.sans-serif'] = ['SimHei', 'Microsoft YaHei']
        plt.rcParams['axes.unicode_minus'] = False

    def _clear_depth_artists(self):
        """移除上一帧动态层 artist（保留轴/网格/刻度静态层）"""
        for artist in self._depth_artists:
            try:
                artist.remove()
            except Exception as e:
                logger.debug(f"order_book depth: {e}")
        self._depth_artists = []

    def update_data(self, bids: List[Dict], asks: List[Dict]):
        """更新订单簿数据（R267 blit：动态层局部重绘，轴范围变化时重建背景）"""
        try:
            bids, asks = _norm_levels(bids, reverse=True), _norm_levels(asks)
            if bids and asks and asks[0]['price'] < bids[0]['price']:
                bids = asks = None
            # 空/坏数据：移除动态层并全量重绘（blit 背景失效，防残留）
            if not bids or not asks:
                self._clear_depth_artists()
                self._blit.invalidate()
                self.draw()
                return

            # 处理买盘数据
            bid_prices = [bid['price'] for bid in bids]
            bid_volumes = [bid['volume'] for bid in bids]

            # 处理卖盘数据
            ask_prices = [ask['price'] for ask in asks]
            ask_volumes = [ask['volume'] for ask in asks]

            # 计算累计量
            bid_cumulative = np.cumsum(bid_volumes[::-1])[::-1]  # 从高价到低价累计
            ask_cumulative = np.cumsum(ask_volumes)  # 从低价到高价累计

            # 移除上一帧动态层，重建本帧（保留静态轴配置）
            self._clear_depth_artists()

            # 绘制买盘（红色）
            self._depth_artists.append(self.ax.fill_between(
                bid_prices, 0, bid_cumulative,
                step='post', alpha=0.7, color='#E74C3C', label='买盘'))
            self._depth_artists.append(self.ax.plot(
                bid_prices, bid_cumulative,
                color='#C0392B', linewidth=2, drawstyle='steps-post')[0])

            # 绘制卖盘（绿色）
            self._depth_artists.append(self.ax.fill_between(
                ask_prices, 0, ask_cumulative,
                step='pre', alpha=0.7, color='#27AE60', label='卖盘'))
            self._depth_artists.append(self.ax.plot(
                ask_prices, ask_cumulative,
                color='#229954', linewidth=2, drawstyle='steps-pre')[0])

            # 图例（动态层：跟随重建，避免背景残留旧图例）
            self._depth_artists.append(self.ax.legend(loc='upper right'))

            # 设置坐标轴范围（变化时 blit 背景含旧刻度，必须失效重建）
            all_prices = bid_prices + ask_prices
            if all_prices:
                price_range = max(all_prices) - min(all_prices)
                margin = price_range * 0.05
                new_xlim = (min(all_prices) - margin, max(all_prices) + margin)
                old_xlim = self.ax.get_xlim()
                self.ax.set_xlim(*new_xlim)
                if old_xlim != new_xlim:
                    self._blit.invalidate()

            all_volumes = list(bid_cumulative) + list(ask_cumulative)
            if all_volumes:
                new_ylim = (0, max(all_volumes) * 1.1)
                old_ylim = self.ax.get_ylim()
                self.ax.set_ylim(*new_ylim)
                if old_ylim != new_ylim:
                    self._blit.invalidate()

            # blit 局部重绘（首帧/失效后自动全量 draw+copy 重建背景，失败回退 draw_idle）
            self._blit.render(self._depth_artists)

        except Exception as e:
            logger.error(f"更新订单簿深度图失败: {e}")
            # 异常时确保画布最终被刷新，避免画面卡死
            try:
                self.draw_idle()
            except Exception:
                pass


class OrderBookWidget(QWidget):
    """
    订单簿组件
    提供专业的订单簿数据显示和分析功能
    """

    # 信号定义
    price_selected = pyqtSignal(float)     # 价格选择信号
    order_analyzed = pyqtSignal(dict)      # 订单分析信号
    depth_changed = pyqtSignal(int)        # 深度变更信号

    def __init__(self, parent=None, event_bus: EventBus = None):
        super().__init__(parent)

        self.event_bus = event_bus
        self.current_symbol = None
        self.order_book_data = {}

        # 显示设置
        self.display_depth = 20
        self.show_cumulative = True
        self.show_percentage = True
        self.price_precision = 2

        # 数据缓存
        self.historical_snapshots = []
        self.max_snapshots = 100

        self.init_ui()
        self.setup_event_connections()

        logger.info("OrderBookWidget 初始化完成")

    def init_ui(self):
        """初始化用户界面"""
        layout = QVBoxLayout(self)
        layout.setContentsMargins(5, 5, 5, 5)
        layout.setSpacing(5)

        # 控制面板
        control_panel = self._create_control_panel()
        layout.addWidget(control_panel)

        # 主要内容区域
        main_splitter = QSplitter(Qt.Horizontal)

        # 左侧：订单簿表格
        left_panel = self._create_order_book_table()
        main_splitter.addWidget(left_panel)

        # 右侧：深度图表和分析
        right_panel = self._create_analysis_panel()
        main_splitter.addWidget(right_panel)

        # 设置分割比例
        main_splitter.setSizes([400, 300])
        layout.addWidget(main_splitter)

        # 统计信息面板
        stats_panel = self._create_stats_panel()
        layout.addWidget(stats_panel)

    def _create_control_panel(self) -> QWidget:
        """创建控制面板"""
        panel = QFrame()
        panel.setFrameStyle(QFrame.StyledPanel)
        panel.setMaximumHeight(50)

        layout = QHBoxLayout(panel)

        # 显示深度设置
        layout.addWidget(QLabel("显示深度:"))
        self.depth_spin = QSpinBox()
        self.depth_spin.setRange(5, 50)
        self.depth_spin.setValue(self.display_depth)
        self.depth_spin.valueChanged.connect(self._on_depth_changed)
        layout.addWidget(self.depth_spin)

        # 价格精度设置
        layout.addWidget(QLabel("价格精度:"))
        self.precision_spin = QSpinBox()
        self.precision_spin.setRange(0, 6)
        self.precision_spin.setValue(self.price_precision)
        self.precision_spin.valueChanged.connect(self._on_precision_changed)
        layout.addWidget(self.precision_spin)

        # 显示选项
        self.cumulative_check = QCheckBox("显示累计")
        self.cumulative_check.setChecked(self.show_cumulative)
        self.cumulative_check.toggled.connect(self._on_cumulative_toggled)
        layout.addWidget(self.cumulative_check)

        self.percentage_check = QCheckBox("显示百分比")
        self.percentage_check.setChecked(self.show_percentage)
        self.percentage_check.toggled.connect(self._on_percentage_toggled)
        layout.addWidget(self.percentage_check)

        layout.addStretch()

        # 分析按钮
        self.analyze_btn = QPushButton("深度分析")
        self.analyze_btn.clicked.connect(self._perform_depth_analysis)
        layout.addWidget(self.analyze_btn)

        # 导出按钮
        self.export_btn = QPushButton("导出数据")
        self.export_btn.clicked.connect(self._export_data)
        layout.addWidget(self.export_btn)

        return panel

    def _create_order_book_table(self) -> QWidget:
        """创建订单簿表格"""
        group = QGroupBox("订单簿")
        layout = QVBoxLayout(group)

        # 创建表格
        self.order_table = QTableWidget()

        # 根据显示选项设置列
        self._setup_table_columns()

        # 设置表格属性
        self.order_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.order_table.verticalHeader().setVisible(False)
        self.order_table.itemClicked.connect(self._on_table_item_clicked)

        layout.addWidget(self.order_table)

        return group

    def _setup_table_columns(self):
        """设置表格列"""
        columns = ["档位", "买量", "买价", "卖价", "卖量"]

        if self.show_cumulative:
            columns.extend(["买累计", "卖累计"])

        if self.show_percentage:
            columns.extend(["买占比", "卖占比"])

        self.order_table.setColumnCount(len(columns))
        self.order_table.setHorizontalHeaderLabels(columns)

        # 调整列宽
        header = self.order_table.horizontalHeader()
        for i in range(len(columns)):
            if i < 5:  # 基础列
                header.resizeSection(i, 80)
            else:  # 扩展列
                header.resizeSection(i, 70)

    def _create_analysis_panel(self) -> QWidget:
        """创建分析面板"""
        group = QGroupBox("深度分析")
        layout = QVBoxLayout(group)

        # 深度图表
        self.depth_chart = OrderBookDepthChart()
        layout.addWidget(self.depth_chart)

        # 分析指标
        metrics_frame = QFrame()
        metrics_layout = QGridLayout(metrics_frame)

        # 创建分析指标标签
        self.metrics_labels = {}
        metrics_items = [
            ("买卖比", "buy_sell_ratio"),
            ("价差", "spread"),
            ("中间价", "mid_price"),
            ("不平衡度", "imbalance"),
            ("深度强度", "depth_strength"),
            ("价格影响", "price_impact"),
            ("VWAP", "vwap"),
            ("TWAP", "twap"),
            ("买卖压力指数", "buy_sell_pressure"),
            ("订单流不平衡度", "order_flow_imbalance")
        ]

        for i, (label, key) in enumerate(metrics_items):
            row, col = i // 2, (i % 2) * 2
            metrics_layout.addWidget(QLabel(f"{label}:"), row, col)

            value_label = QLabel("--")
            value_label.setStyleSheet("font-weight: bold; color: #2E86AB;")
            metrics_layout.addWidget(value_label, row, col + 1)

            self.metrics_labels[key] = value_label

        layout.addWidget(metrics_frame)

        return group

    def _create_stats_panel(self) -> QWidget:
        """创建统计信息面板"""
        panel = QFrame()
        panel.setFrameStyle(QFrame.StyledPanel)
        panel.setMaximumHeight(60)

        layout = QHBoxLayout(panel)

        # 实时统计
        self.total_bid_volume = QLabel("总买量: --")
        self.total_ask_volume = QLabel("总卖量: --")
        self.weighted_bid_price = QLabel("加权买价: --")
        self.weighted_ask_price = QLabel("加权卖价: --")
        self.update_time = QLabel("更新时间: --")

        layout.addWidget(self.total_bid_volume)
        layout.addWidget(self.total_ask_volume)
        layout.addWidget(self.weighted_bid_price)
        layout.addWidget(self.weighted_ask_price)
        layout.addStretch()
        layout.addWidget(self.update_time)
        return panel

    def setup_event_connections(self):
        """设置事件连接"""
        if self.event_bus:
            # 订阅订单簿数据事件
            self.event_bus.subscribe(OrderBookEvent, self._handle_order_book_event)
            logger.info("OrderBookWidget 事件连接已建立")

    def _on_depth_changed(self, depth: int):
        """深度变更处理"""
        self.display_depth = depth
        self.depth_changed.emit(depth)
        self._update_table_display()
        logger.debug(f"订单簿显示深度已调整为: {depth}")

    def _on_precision_changed(self, precision: int):
        """价格精度变更处理"""
        self.price_precision = precision
        self._update_table_display()
        logger.debug(f"价格精度已调整为: {precision}")

    def _on_cumulative_toggled(self, checked: bool):
        """累计显示切换"""
        self.show_cumulative = checked
        self._setup_table_columns()
        self._update_table_display()

    def _on_percentage_toggled(self, checked: bool):
        """百分比显示切换"""
        self.show_percentage = checked
        self._setup_table_columns()
        self._update_table_display()

    def _on_table_item_clicked(self, item: QTableWidgetItem):
        """表格项点击处理"""
        try:
            row = item.row()

            # 获取价格列的数据
            buy_price_item = self.order_table.item(row, 2)  # 买价列
            sell_price_item = self.order_table.item(row, 3)  # 卖价列

            if buy_price_item and buy_price_item.text() != "--":
                price = float(buy_price_item.text())
                self.price_selected.emit(price)
            elif sell_price_item and sell_price_item.text() != "--":
                price = float(sell_price_item.text())
                self.price_selected.emit(price)

        except (ValueError, AttributeError) as e:
            logger.warning(f"处理表格点击事件失败: {e}")

    @pyqtSlot(object)
    def _handle_order_book_event(self, event: OrderBookEvent):
        """处理订单簿事件"""
        try:
            data = event.order_book_data
            symbol = data.get('symbol')

            if symbol:
                if self.current_symbol and symbol != self.current_symbol:
                    self.clear_data()  # 换股全清防旧盘口挂新股名下/指标跨股混合
                self.current_symbol = symbol
                import copy as _copy
                self.order_book_data = _copy.deepcopy(data)

                # 保存历史快照
                self._save_snapshot(data)

                # 更新显示
                self._update_display()

                logger.debug(f"收到 {symbol} 的订单簿数据")

        except Exception as e:
            logger.error(f"处理订单簿事件失败: {e}")

    def _save_snapshot(self, data: Dict):
        """保存订单簿快照"""
        import copy as _copy
        _ts = data.get('timestamp') or data.get('update_time')
        if isinstance(_ts, datetime):
            _now = datetime.now(_ts.tzinfo) if _ts.tzinfo else datetime.now()
            if (_ts - _now).total_seconds() > 60:
                _ts = None  # 未来时间戳未评估,不进TWAP/VWAP窗口
        elif not hasattr(_ts, 'strftime'):
            _ts = None
        snapshot = {
            'timestamp': _ts,
            'received_at': datetime.now(),
            'source_time_known': _ts is not None,
            'data': _copy.deepcopy(data)
        }

        self.historical_snapshots.append(snapshot)

        # 保持最大快照数量
        if len(self.historical_snapshots) > self.max_snapshots:
            self.historical_snapshots = self.historical_snapshots[-self.max_snapshots:]

    def _update_display(self):
        """更新显示"""
        if not self.order_book_data:
            return

        try:
            # 更新表格
            self._update_table_display()

            # 更新深度图表
            self._update_depth_chart()

            # 更新分析指标
            self._update_analysis_metrics()

            # 更新统计信息
            self._update_stats()

        except Exception as e:
            logger.error(f"更新订单簿显示失败: {e}")

    def _update_table_display(self):
        """更新表格显示"""
        if not self.order_book_data:
            return

        bids, asks = _norm_book(self.order_book_data)
        if bids is None:
            self.order_table.setRowCount(0)
            return
        # 确保有足够的数据
        max_depth = min(self.display_depth, max(len(bids), len(asks)))
        self.order_table.setRowCount(max_depth)

        # 计算累计量和总量
        total_bid_volume = sum(bid['volume'] for bid in bids)
        total_ask_volume = sum(ask['volume'] for ask in asks)

        bid_cumulative = 0
        ask_cumulative = 0

        for i in range(max_depth):
            # 档位
            self.order_table.setItem(i, 0, QTableWidgetItem(str(i + 1)))

            # 买盘数据
            if i < len(bids):
                bid = bids[i]
                bid_volume = bid['volume']
                bid_price = bid['price']
                bid_cumulative += bid_volume

                # 买量
                buy_volume_item = QTableWidgetItem(f"{bid_volume:,.0f}")
                buy_volume_item.setForeground(QColor("#E74C3C"))
                self.order_table.setItem(i, 1, buy_volume_item)

                # 买价
                buy_price_item = QTableWidgetItem(f"{bid_price:.{self.price_precision}f}")
                buy_price_item.setForeground(QColor("#E74C3C"))
                buy_price_item.setFont(QFont("Consolas", 9, QFont.Bold))
                self.order_table.setItem(i, 2, buy_price_item)
            else:
                self.order_table.setItem(i, 1, QTableWidgetItem("--"))
                self.order_table.setItem(i, 2, QTableWidgetItem("--"))

            # 卖盘数据
            if i < len(asks):
                ask = asks[i]
                ask_volume = ask['volume']
                ask_price = ask['price']
                ask_cumulative += ask_volume

                # 卖价
                sell_price_item = QTableWidgetItem(f"{ask_price:.{self.price_precision}f}")
                sell_price_item.setForeground(QColor("#27AE60"))
                sell_price_item.setFont(QFont("Consolas", 9, QFont.Bold))
                self.order_table.setItem(i, 3, sell_price_item)

                # 卖量
                sell_volume_item = QTableWidgetItem(f"{ask_volume:,.0f}")
                sell_volume_item.setForeground(QColor("#27AE60"))
                self.order_table.setItem(i, 4, sell_volume_item)
            else:
                self.order_table.setItem(i, 3, QTableWidgetItem("--"))
                self.order_table.setItem(i, 4, QTableWidgetItem("--"))

            # 累计量（如果启用）
            col_offset = 5
            if self.show_cumulative:
                if i < len(bids):
                    self.order_table.setItem(i, col_offset,
                                             QTableWidgetItem(f"{bid_cumulative:,.0f}"))
                else:
                    self.order_table.setItem(i, col_offset, QTableWidgetItem("--"))

                if i < len(asks):
                    self.order_table.setItem(i, col_offset + 1,
                                             QTableWidgetItem(f"{ask_cumulative:,.0f}"))
                else:
                    self.order_table.setItem(i, col_offset + 1, QTableWidgetItem("--"))

                col_offset += 2

            # 百分比（如果启用）
            if self.show_percentage:
                if i < len(bids) and total_bid_volume > 0:
                    bid_pct = (bid_volume / total_bid_volume) * 100
                    self.order_table.setItem(i, col_offset,
                                             QTableWidgetItem(f"{bid_pct:.1f}%"))
                else:
                    self.order_table.setItem(i, col_offset, QTableWidgetItem("--"))

                if i < len(asks) and total_ask_volume > 0:
                    ask_pct = (ask_volume / total_ask_volume) * 100
                    self.order_table.setItem(i, col_offset + 1,
                                             QTableWidgetItem(f"{ask_pct:.1f}%"))
                else:
                    self.order_table.setItem(i, col_offset + 1, QTableWidgetItem("--"))

    def _update_depth_chart(self):
        """更新深度图表"""
        if not self.order_book_data:
            return

        bids, asks = _norm_book(self.order_book_data)
        if bids is None:
            bids, asks = [], []
        # 限制显示的深度
        display_bids = bids[:self.display_depth]
        display_asks = asks[:self.display_depth]

        self.depth_chart.update_data(display_bids, display_asks)

    def _update_analysis_metrics(self):
        """更新分析指标"""
        if not self.order_book_data:
            return

        bids, asks = _norm_book(self.order_book_data)
        if not bids or not asks:
            for label in self.metrics_labels.values():
                label.setText("--")  # 空/坏/交叉盘口清旧指标不挂陈旧值
            return
        try:
            best_bid = bids[0]['price']
            best_ask = asks[0]['price']

            # 买卖比
            total_bid_volume = sum(bid['volume'] for bid in bids[:10])
            total_ask_volume = sum(ask['volume'] for ask in asks[:10])
            buy_sell_ratio = total_bid_volume / total_ask_volume if total_ask_volume > 0 else None

            # 价差
            spread = best_ask - best_bid

            # 中间价
            mid_price = (best_bid + best_ask) / 2

            # 不平衡度
            imbalance = ((total_bid_volume - total_ask_volume) / (total_bid_volume + total_ask_volume) * 100
                         if (total_bid_volume + total_ask_volume) > 0 else None)

            # 深度强度（前5档的平均量）
            depth_strength = (sum(bid['volume'] for bid in bids[:5]) +
                              sum(ask['volume'] for ask in asks[:5])) / 10

            # 价格影响（1%数量对价格的影响）
            target_volume = (total_bid_volume + total_ask_volume) * 0.01
            price_impact = self._calculate_price_impact(bids, asks, target_volume)

            # 计算新指标
            vwap = self._calculate_vwap(bids, asks)
            twap = self._calculate_twap()
            buy_sell_pressure = self._calculate_buy_sell_pressure(bids, asks)
            order_flow_imbalance = self._calculate_order_flow_imbalance(bids, asks)

            # 更新显示
            self.metrics_labels['buy_sell_ratio'].setText(
                f"{buy_sell_ratio:.2f}" if buy_sell_ratio is not None else "--")
            self.metrics_labels['spread'].setText(f"{spread:.{self.price_precision}f}")
            self.metrics_labels['mid_price'].setText(f"{mid_price:.{self.price_precision}f}")
            self.metrics_labels['imbalance'].setText(
                f"{imbalance:.1f}%" if imbalance is not None else "--")
            self.metrics_labels['depth_strength'].setText(f"{depth_strength:,.0f}")
            self.metrics_labels['price_impact'].setText(
                f"{price_impact:.{self.price_precision}f}" if price_impact is not None else "--")
            
            # 更新新指标显示
            self.metrics_labels['vwap'].setText(
                f"{vwap:.{self.price_precision}f}" if vwap is not None else "--")
            self.metrics_labels['twap'].setText(
                f"{twap:.{self.price_precision}f}" if twap is not None else "--")
            self.metrics_labels['buy_sell_pressure'].setText(
                f"{buy_sell_pressure:.2f}" if buy_sell_pressure is not None else "--")
            self.metrics_labels['order_flow_imbalance'].setText(
                f"{order_flow_imbalance:.2f}" if order_flow_imbalance is not None else "--")

        except Exception as e:
            logger.error(f"计算分析指标失败: {e}")
            for _k in self.metrics_labels:
                self.metrics_labels[_k].setText("--")

    def _calculate_price_impact(self, bids: List[Dict], asks: List[Dict], volume: float) -> float:
        """计算价格影响"""
        try:
            # 简化的价格影响计算
            bids, asks = _norm_levels(bids, reverse=True), _norm_levels(asks)
            if not bids or not asks or isinstance(volume, bool) \
                    or not isinstance(volume, (int, float)) or not math.isfinite(volume) or volume <= 0:
                return None  # 无/坏盘口或量无效未知,不冒充完全平衡
            if asks[0]['price'] < bids[0]['price']:
                return None
            best_bid = bids[0]['price']
            best_ask = asks[0]['price']

            # 计算买入指定数量需要的平均价格
            remaining_volume = volume
            total_cost = 0

            for ask in asks:
                if remaining_volume <= 0:
                    break

                take_volume = min(remaining_volume, ask['volume'])
                total_cost += take_volume * ask['price']
                remaining_volume -= take_volume

            if volume > 0 and remaining_volume <= 0:
                avg_price = total_cost / volume
                return avg_price - best_ask
            return None  # 深度不足/量无效未知,不报0冲击

        except Exception as e:
            logger.error(f"计算价格影响失败: {e}")
            return None

    def _update_stats(self):
        """更新统计信息"""
        if not self.order_book_data:
            for _a,_t in (('total_bid_volume','总买量: --'),('total_ask_volume','总卖量: --'),('weighted_bid_price','加权买价: --'),('weighted_ask_price','加权卖价: --'),('update_time','更新时间: --')):
                _w=getattr(self,_a,None)
                if _w is not None: _w.setText(_t)
            return

        bids, asks = _norm_book(self.order_book_data)
        if bids is None:
            for _a, _t in (('total_bid_volume', '总买量: --'), ('total_ask_volume', '总卖量: --'),
                           ('weighted_bid_price', '加权买价: --'), ('weighted_ask_price', '加权卖价: --'),
                           ('update_time', '更新时间: --')):
                _w = getattr(self, _a, None)
                if _w is not None: _w.setText(_t)
            return
        total_bid_volume = sum(bid['volume'] for bid in bids)
        total_ask_volume = sum(ask['volume'] for ask in asks)
        weighted_bid_price = (sum(bid['price'] * bid['volume'] for bid in bids) / total_bid_volume
                              if bids and total_bid_volume > 0 else None)
        weighted_ask_price = (sum(ask['price'] * ask['volume'] for ask in asks) / total_ask_volume
                              if asks and total_ask_volume > 0 else None)
        self.total_bid_volume.setText(f"总买量: {total_bid_volume:,.0f}" if bids else "总买量: --")
        self.total_ask_volume.setText(f"总卖量: {total_ask_volume:,.0f}" if asks else "总卖量: --")
        self.weighted_bid_price.setText(
            f"加权买价: {weighted_bid_price:.{self.price_precision}f}" if weighted_bid_price else "加权买价: --")
        self.weighted_ask_price.setText(
            f"加权卖价: {weighted_ask_price:.{self.price_precision}f}" if weighted_ask_price else "加权卖价: --")
        # 更新时间:源时间戳须datetime且不未来(容忍60s时钟偏差),否则显--不造新鲜
        _ts = self.order_book_data.get('timestamp') or self.order_book_data.get('update_time')
        _ts_ok = hasattr(_ts, 'strftime') and isinstance(_ts, datetime)
        if _ts_ok:
            _now = datetime.now(_ts.tzinfo) if _ts.tzinfo else datetime.now()
            if (_ts - _now).total_seconds() > 60:
                _ts_ok = False
        self.update_time.setText(
            f"更新时间: {_ts.strftime('%H:%M:%S')}" if _ts_ok else "更新时间: --（时间戳未评估）")

    def _perform_depth_analysis(self):
        """执行深度分析"""
        if not self.order_book_data:
            return

        try:
            bids, asks = _norm_book(self.order_book_data)
            if bids is None:
                bids, asks = [], []
            # 执行更深入的分析
            analysis_result = {
                'timestamp': datetime.now(),
                'symbol': self.current_symbol,
                'market_depth': len(bids) + len(asks),
                'liquidity_score': self._calculate_liquidity_score(bids, asks),
                'volatility_indicator': self._calculate_volatility_indicator(),
                'market_pressure': self._calculate_market_pressure(bids, asks)
            }

            self.order_analyzed.emit(analysis_result)
            logger.info(f"订单簿深度分析完成: {analysis_result}")

        except Exception as e:
            logger.error(f"执行深度分析失败: {e}")

    def _calculate_liquidity_score(self, bids: List[Dict], asks: List[Dict]) -> float:
        """计算流动性评分"""
        try:
            bids, asks = _norm_levels(bids, reverse=True), _norm_levels(asks)
            if not bids or not asks:
                return None  # 无盘口未知,不冒充完全平衡

            # 基于订单簿深度和数量的流动性评分
            total_volume = sum(bid['volume'] for bid in bids) + sum(ask['volume'] for ask in asks)
            depth_count = len(bids) + len(asks)

            # 简化的流动性评分算法
            liquidity_score = math.log(total_volume + 1) * math.log(depth_count + 1)
            return min(liquidity_score / 100, 1.0)  # 归一化到0-1

        except Exception as e:
            logger.error(f"计算流动性评分失败: {e}")
            return None  # 样本不足/失败未知,不报0低波动/零流动性

    def _calculate_volatility_indicator(self) -> float:
        """计算波动性指标"""
        try:
            if len(self.historical_snapshots) < 2:
                return None  # 样本不足/失败未知,不报0低波动/零流动性

            # 基于历史快照计算价格波动
            recent_snapshots = self.historical_snapshots[-10:]  # 最近10个快照
            mid_prices = []

            for snapshot in recent_snapshots:
                data = snapshot['data']
                bids = data.get('bids', [])
                asks = data.get('asks', [])

                if bids and asks:
                    mid_price = (bids[0]['price'] + asks[0]['price']) / 2
                    mid_prices.append(mid_price)

            if len(mid_prices) < 2:
                return None  # 样本不足/失败未知,不报0低波动/零流动性

            # 计算价格变化的标准差
            price_changes = [abs(mid_prices[i] - mid_prices[i-1]) for i in range(1, len(mid_prices))]
            volatility = np.std(price_changes) if price_changes else None

            return volatility

        except Exception as e:
            logger.error(f"计算波动性指标失败: {e}")
            return None  # 样本不足/失败未知,不报0低波动/零流动性

    def _calculate_market_pressure(self, bids: List[Dict], asks: List[Dict]) -> str:
        """计算市场压力"""
        try:
            bids, asks = _norm_levels(bids, reverse=True), _norm_levels(asks)
            if not bids or not asks:
                return "未知"

            total_bid_volume = sum(bid['volume'] for bid in bids[:5])  # 前5档
            total_ask_volume = sum(ask['volume'] for ask in asks[:5])

            if total_ask_volume <= 0 or total_bid_volume < 0:
                return "未知"
            ratio = total_bid_volume / total_ask_volume

            if ratio > 1.5:
                return "买盘压力"
            elif ratio < 0.67:
                return "卖盘压力"
            else:
                return "平衡"

        except Exception as e:
            logger.error(f"计算市场压力失败: {e}")
            return "未知"

    def _calculate_vwap(self, bids: List[Dict], asks: List[Dict], time_window: int = 300) -> float:
        """
        计算成交量加权平均价 (VWAP)
        
        Args:
            bids: 买盘数据
            asks: 卖盘数据
            time_window: 时间窗口（秒），默认5分钟
        
        Returns:
            VWAP值
        """
        try:
            bids, asks = _norm_levels(bids, reverse=True), _norm_levels(asks)
            if not bids or not asks:
                return None  # 无盘口未知,不冒充完全平衡
            
            # 获取时间窗口内的历史快照
            cutoff_time = datetime.now() - timedelta(seconds=time_window)
            relevant_snapshots = [
                s for s in self.historical_snapshots 
                if s['timestamp'] >= cutoff_time
            ]
            
            if not relevant_snapshots:
                # 如果没有历史数据，使用当前订单簿计算
                total_value = sum(bid['price'] * bid['volume'] for bid in bids)
                total_value += sum(ask['price'] * ask['volume'] for ask in asks)
                total_volume = sum(bid['volume'] for bid in bids) + sum(ask['volume'] for ask in asks)
                return total_value / total_volume if total_volume > 0 else None
            
            # 使用历史快照计算VWAP
            total_value = 0.0
            total_volume = 0.0
            
            for snapshot in relevant_snapshots:
                data = snapshot['data']
                snapshot_bids = _norm_levels(data.get('bids', []), reverse=True) or []
                snapshot_asks = _norm_levels(data.get('asks', [])) or []
                
                for bid in snapshot_bids:
                    total_value += bid['price'] * bid['volume']
                    total_volume += bid['volume']
                
                for ask in snapshot_asks:
                    total_value += ask['price'] * ask['volume']
                    total_volume += ask['volume']
            
            return total_value / total_volume if total_volume > 0 else None
        
        except Exception as e:
            logger.error(f"计算VWAP失败: {e}")
            return None

    def _calculate_twap(self, time_window: int = 300) -> float:
        """
        计算时间加权平均价 (TWAP)
        
        Args:
            time_window: 时间窗口（秒），默认5分钟
        
        Returns:
            TWAP值
        """
        try:
            if len(self.historical_snapshots) < 2:
                return None  # 快照不足未知,不显示0.000
            
            # 获取时间窗口内的历史快照
            cutoff_time = datetime.now() - timedelta(seconds=time_window)
            relevant_snapshots = [
                s for s in self.historical_snapshots 
                if s['timestamp'] >= cutoff_time
            ]
            
            if not relevant_snapshots:
                return None  # 快照不足未知,不显示0.000
            
            # 计算每个快照的中间价
            mid_prices = []
            for snapshot in relevant_snapshots:
                data = snapshot.get('data') if isinstance(snapshot, dict) else None
                bids, asks = _norm_book(data) if isinstance(data, dict) else (None, None)
                if bids and asks:
                    mid_prices.append((bids[0]['price'] + asks[0]['price']) / 2)
            
            if not mid_prices:
                return None  # 快照不足未知,不显示0.000
            
            # 计算时间加权平均价
            total_weighted_price = 0.0
            total_weight = 0.0
            
            for i, price in enumerate(mid_prices):
                # 时间权重：越新的数据权重越大
                weight = (i + 1) / len(mid_prices)
                total_weighted_price += price * weight
                total_weight += weight
            
            return total_weighted_price / total_weight if total_weight > 0 else 0.0
        
        except Exception as e:
            logger.error(f"计算TWAP失败: {e}")
            return None  # 快照不足未知,不显示0.000

    def _calculate_buy_sell_pressure(self, bids: List[Dict], asks: List[Dict]) -> float:
        """
        计算买卖压力指数
        
        Args:
            bids: 买盘数据
            asks: 卖盘数据
        
        Returns:
            买卖压力指数，范围[-1, 1]，正值表示买盘压力，负值表示卖盘压力
        """
        try:
            bids, asks = _norm_levels(bids, reverse=True), _norm_levels(asks)
            if not bids or not asks:
                return None  # 无盘口未知,不冒充完全平衡
            
            total_bid_volume = sum(bid['volume'] for bid in bids)
            total_ask_volume = sum(ask['volume'] for ask in asks)
            
            total_volume = total_bid_volume + total_ask_volume
            if total_volume == 0:
                return None
            
            # 买卖压力指数
            pressure = (total_bid_volume - total_ask_volume) / total_volume
            return pressure
        
        except Exception as e:
            logger.error(f"计算买卖压力指数失败: {e}")
            return None

    def _calculate_order_flow_imbalance(self, bids: List[Dict], asks: List[Dict]) -> float:
        """
        计算订单流不平衡度
        
        Args:
            bids: 买盘数据
            asks: 卖盘数据
        
        Returns:
            订单流不平衡度，范围[0, 1]，值越大表示不平衡度越高
        """
        try:
            bids, asks = _norm_levels(bids, reverse=True), _norm_levels(asks)
            if not bids or not asks:
                return None  # 无盘口未知,不冒充完全平衡
            
            total_bid_volume = sum(bid['volume'] for bid in bids)
            total_ask_volume = sum(ask['volume'] for ask in asks)
            
            total_volume = total_bid_volume + total_ask_volume
            if total_volume == 0:
                return None
            
            # 订单流不平衡度
            imbalance = abs(total_bid_volume - total_ask_volume) / total_volume
            return imbalance
        
        except Exception as e:
            logger.error(f"计算订单流不平衡度失败: {e}")
            return None

    def _export_data(self):
        """导出订单簿数据"""
        try:
            if not self.order_book_data:
                logger.warning("没有可导出的订单簿数据")
                return

            # 这里可以实现数据导出功能
            # 例如导出为CSV、JSON等格式
            logger.info("订单簿数据导出功能待实现")

        except Exception as e:
            logger.error(f"导出订单簿数据失败: {e}")

    def set_symbol(self, symbol: str):
        """设置当前股票代码:全清表格/指标防旧股残留"""
        self.current_symbol = symbol
        self.clear_data()

    def get_current_data(self) -> Dict:
        """获取当前订单簿数据"""
        import copy as _c; return _c.deepcopy(self.order_book_data)

    def clear_data(self):
        """清空数据"""
        self.order_book_data.clear()
        self.historical_snapshots.clear()
        self.order_table.setRowCount(0)

        # 重置分析指标
        for label in self.metrics_labels.values():
            label.setText("--")

        # 重置统计信息
        self.total_bid_volume.setText("总买量: --")
        self.total_ask_volume.setText("总卖量: --")
        self.weighted_bid_price.setText("加权买价: --")
        self.weighted_ask_price.setText("加权卖价: --")
        self.update_time.setText("更新时间: --")
