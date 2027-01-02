#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
统一数据管理对话框

整合了原有的6个数据管理相关对话框，提供一站式数据管理解决方案：
- 数据导入（支持向导模式）
- 导入历史查看
- 数据导出（基础+高级）
- 数据库管理（备份、清理、优化）
- 数据统计和概览
- 数据源管理
- 数据质量监控

作者: FactorWeave-Quant团队
版本: 2.0
更新日期: 2026-05-13

废弃文件（向后兼容）：
- data_management_dialog.py
- data_import_wizard_dialog.py
- import_history_dialog.py
- database_admin_dialog.py
- data_export_dialog.py
- advanced_data_export_dialog.py
"""

from core.bool_parsing import strict_bool
import sys
import os
import json
import warnings
from typing import Dict, List, Any, Optional
from datetime import datetime, timedelta
from pathlib import Path

from PyQt5.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QGridLayout, QWidget,
    QLabel, QPushButton, QFrame, QSplitter, QScrollArea,
    QTableWidget, QTableWidgetItem, QTextEdit, QProgressBar,
    QGroupBox, QTabWidget, QTreeWidget, QTreeWidgetItem,
    QApplication, QHeaderView, QComboBox, QLineEdit,
    QDateEdit, QSpinBox, QCheckBox, QListWidget, QListWidgetItem,
    QMessageBox, QMenu, QToolBar, QAction, QStatusBar,
    QDialogButtonBox, QFormLayout, QStackedWidget,
    QFileDialog, QInputDialog, QAbstractItemView
)
from PyQt5.QtCore import Qt, QTimer, QThread, pyqtSignal, QDate, QSize
from PyQt5.QtGui import QFont, QPalette, QColor, QIcon

from loguru import logger

from .base_dialog import BaseDialog
from core.utils.user_error import show_user_error

logger = logger.bind(module=__name__)


def _strict_count(v):
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None


def _count_display(v):
    _c = _strict_count(v)
    return str(_c) if _c is not None else '--'


def _parse_stock_codes(text: str) -> List[str]:
    """解析用户输入的股票代码（逗号/空格/分号分隔），去重保序。"""
    codes, seen = [], set()
    for tok in str(text or "").replace(";", ",").replace("，", ",").replace(" ", ",").split(","):
        code = tok.strip()
        if code and code not in seen:
            seen.add(code)
            codes.append(code)
    return codes


class DataImportThread(QThread):
    """数据导入工作线程：接真实 import_stock_data_with_validation，
    无股票/导入0只一律 import_failed，绝不回退硬编码股票冒充导入。"""

    progress_updated = pyqtSignal(int, str)
    import_completed = pyqtSignal(str)
    import_failed = pyqtSignal(str)

    def __init__(self, import_config: Dict[str, Any]):
        super().__init__()
        self.import_config = import_config

    def _resolve_codes(self, provider) -> List[str]:
        stock_range = self.import_config.get('stock_range', '')
        if stock_range == '自定义列表':
            return _parse_stock_codes(self.import_config.get('custom_codes', ''))
        if stock_range in ('沪深300', '中证500'):
            raise ValueError(
                f"{stock_range} 成分股数据源未接入，请改用「自定义列表」输入股票代码")
        codes = provider.get_real_stock_list(market='all', limit=0) or []
        codes = [str(c) for c in codes]
        if stock_range == '创业板':
            codes = [c for c in codes if c.startswith(('300', '301'))]
        elif stock_range != '全部A股':
            raise ValueError(f"不支持的股票范围: {stock_range}")
        return codes

    def run(self):
        try:
            self.progress_updated.emit(5, "正在初始化数据导入引擎...")
            data_type = self.import_config.get('data_type', '股票数据')
            if data_type != '股票数据':
                self.import_failed.emit(
                    f"数据类型「{data_type}」导入未接入，当前仅支持股票K线导入")
                return

            from core.real_data_provider import get_real_data_provider
            provider = get_real_data_provider()

            self.progress_updated.emit(15, "获取股票列表...")
            codes = self._resolve_codes(provider)
            if not codes:
                self.import_failed.emit("未获取到任何股票代码，导入未执行（不使用默认股票回退）")
                return
            if self.isInterruptionRequested():
                self.import_failed.emit("导入已被中断，未执行")
                return

            total = len(codes)
            done = {'n': 0}

            def _progress(msg):
                done['n'] += 1
                pct = 20 + int(75 * done['n'] / max(total, 1))
                self.progress_updated.emit(min(pct, 95), str(msg))

            self.progress_updated.emit(20, f"共 {total} 只股票待导入")
            results = provider.import_stock_data_with_validation(
                codes,
                freq=self.import_config.get('freq', 'D'),
                start_date=self.import_config.get('start_date') or None,
                end_date=self.import_config.get('end_date') or None,
                skip_existing=strict_bool(self.import_config.get('skip_existing', True)),
                progress_callback=_progress,
            )
            if not isinstance(results, dict):
                self.import_failed.emit("导入回执非dict,不计完成")
                return
            imported = _strict_count(results.get('imported_stocks'))
            skipped = _strict_count(results.get('skipped_stocks'))
            failed = _strict_count(results.get('failed_stocks'))
            if imported is None or skipped is None or failed is None:
                self.import_failed.emit("导入计数缺失/非法,不计完成")
                return
            if imported + skipped + failed != total:
                self.import_failed.emit(
                    f"导入计数互核失败: 成功{imported}+跳过{skipped}+失败{failed}!=共{total}")
                return
            from core.bool_parsing import strict_bool as _sb
            _degraded = (_sb(results.get('degraded')) or _sb(results.get('partial'))
                         or bool(results.get('error')) or bool(results.get('errors')))
            summary = f"成功 {imported}, 跳过 {skipped}, 失败 {failed}（共 {total} 只）"
            if imported == 0:
                self.import_failed.emit("导入未完成: " + summary + "；实际导入0只")
                return
            if failed or _degraded:
                self.import_failed.emit("导入部分完成(degraded): " + summary)
                return
            self.progress_updated.emit(100, "导入完成: " + summary)
            self.import_completed.emit("导入完成: " + summary)
        except Exception as e:
            logger.error(f"数据导入失败: {e}")
            self.import_failed.emit(str(e))


class DataExportThread(QThread):
    """数据导出工作线程：未知格式/空数据/空路径一律 export_failed。"""

    progress_updated = pyqtSignal(int, str)
    export_completed = pyqtSignal(str)
    export_failed = pyqtSignal(str)

    SUPPORTED_FORMATS = ('Excel', 'CSV', 'JSON', 'Parquet')

    def __init__(self, export_config: Dict[str, Any]):
        super().__init__()
        self.export_config = export_config

    def run(self):
        try:
            import pandas as pd

            _unknown = sorted(set(self.export_config) - {'format','file_path','data','include_index','include_header','row_limit'})
            if _unknown:
                self.export_failed.emit(f"不支持的导出选项: {_unknown}")
                return
            export_format = self.export_config.get('format', '')
            file_path = self.export_config.get('file_path', '')
            data = self.export_config.get('data', pd.DataFrame())
            from core.bool_parsing import is_valid_bool_value as _ivb
            if not _ivb(self.export_config.get('include_index', False)) or not _ivb(self.export_config.get('include_header', True)):
                self.export_failed.emit("include_index/include_header标记歧义")
                return
            include_index = strict_bool(self.export_config.get('include_index', False))
            include_header = strict_bool(self.export_config.get('include_header', True), default=True)
            row_limit = self.export_config.get('row_limit', 0)
            if isinstance(row_limit, bool) or not isinstance(row_limit, int) or not (0 <= row_limit <= 1000000):
                self.export_failed.emit(f"row_limit须0..1000000整数: {row_limit!r}")
                return
            if export_format in ('JSON', 'Parquet') and not include_header:
                self.export_failed.emit(f"{export_format}不支持关闭列标题选项")
                return
            if export_format == 'JSON' and include_index:
                self.export_failed.emit("JSON不支持包含索引选项")
                return

            if export_format not in self.SUPPORTED_FORMATS:
                self.export_failed.emit(f"不支持的导出格式: {export_format!r}")
                return
            if not file_path:
                self.export_failed.emit("未选择导出文件路径")
                return
            if data is None or (hasattr(data, 'empty') and data.empty) or len(data) == 0:
                self.export_failed.emit("没有可导出的数据（空数据不生成文件）")
                return
            _attrs = dict(getattr(data, 'attrs', {}) or {})
            if _attrs.get('error'):
                self.export_failed.emit(f"数据带错误标记拒绝导出: {_attrs['error']}")
                return
            _degraded = strict_bool(_attrs.get('degraded')) or strict_bool(_attrs.get('partial'))
            if row_limit > 0:
                data = data.head(row_limit)

            self.progress_updated.emit(30, f"导出为{export_format}格式...")
            if export_format == 'Excel':
                data.to_excel(file_path, index=include_index, header=include_header)
            elif export_format == 'CSV':
                data.to_csv(file_path, index=include_index, header=include_header,
                            encoding='utf-8-sig')
            elif export_format == 'JSON':
                data.to_json(file_path, orient='records', date_format='iso')
            elif export_format == 'Parquet':
                data.to_parquet(file_path, index=include_index)

            if _degraded:
                self.export_failed.emit(f"已导出但数据降级(degraded): {file_path}")
                return
            self.progress_updated.emit(100, "导出完成")
            self.export_completed.emit(file_path)
        except Exception as e:
            logger.error(f"数据导出失败: {e}")
            self.export_failed.emit(str(e))


class UnifiedDataManagementDialog(BaseDialog):
    """
    统一数据管理对话框
    
    整合所有数据管理功能，包括：
    - 数据导入（向导模式）
    - 导入历史
    - 数据导出（基础+高级）
    - 数据库管理
    - 数据统计
    - 数据源管理
    """
    
    data_imported = pyqtSignal(dict)
    data_exported = pyqtSignal(str)
    database_updated = pyqtSignal(str)
    
    def __init__(self, parent=None):
        super().__init__(
            parent,
            title="统一数据管理中心",
            size=(1400, 900),
            settings_key="UnifiedDataManagementDialog",
            modal=False,
        )
        self.setWindowIcon(self.style().standardIcon(self.style().SP_DialogApplyButton))
        
        self.current_section = 0
        self.setup_ui()
        self.setup_connections()
        self.load_statistics()
        
        logger.info("统一数据管理对话框初始化完成")
    
    def setup_ui(self):
        """设置UI"""
        main_layout = QHBoxLayout(self)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)
        
        self._create_sidebar(main_layout)
        self._create_content_area(main_layout)
    
    def _create_sidebar(self, parent_layout):
        """创建侧边栏导航"""
        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(220)
        sidebar.setStyleSheet("""
            QFrame#sidebar {
                background-color: #1a1d29;
                border-right: 2px solid #3d4152;
            }
        """)
        
        sidebar_layout = QVBoxLayout(sidebar)
        sidebar_layout.setContentsMargins(0, 20, 0, 20)
        sidebar_layout.setSpacing(5)
        
        title_label = QLabel("数据管理中心")
        title_label.setAlignment(Qt.AlignCenter)
        title_label.setStyleSheet("""
            color: #ff6b35;
            font-size: 16px;
            font-weight: bold;
            padding: 10px;
        """)
        sidebar_layout.addWidget(title_label)
        
        separator = QFrame()
        separator.setFrameShape(QFrame.HLine)
        separator.setStyleSheet("background-color: #3d4152;")
        sidebar_layout.addWidget(separator)
        
        self.nav_buttons = []
        nav_items = [
            ("📊", "数据概览", "overview"),
            ("📥", "数据导入", "import"),
            ("📜", "导入历史", "history"),
            ("📤", "数据导出", "export"),
            ("🗄️", "数据库管理", "database"),
            ("🔗", "数据源管理", "sources"),
            ("📈", "数据质量", "quality"),
        ]
        
        for icon, text, section_id in nav_items:
            btn = self._create_nav_button(icon, text, section_id)
            sidebar_layout.addWidget(btn)
            self.nav_buttons.append(btn)
        
        sidebar_layout.addStretch()
        
        from core.version import get_version as _gv
        version_label = QLabel(f"v{_gv()}")
        version_label.setAlignment(Qt.AlignCenter)
        version_label.setStyleSheet("color: #6c757d; font-size: 11px; padding: 5px;")
        sidebar_layout.addWidget(version_label)
        
        parent_layout.addWidget(sidebar)

        # R293 修复: 原 nav_buttons[0].click() 在 _create_content_area 之前同步触发
        # clicked 信号 → _switch_section 访问尚未创建的 self.stacked_widget (L332)
        # 抛 AttributeError; 改用 setChecked 仅设置选中态，默认页(index 0)即概览
        self.nav_buttons[0].setChecked(True)
    
    def _create_nav_button(self, icon: str, text: str, section_id: str) -> QPushButton:
        """创建导航按钮"""
        btn = QPushButton(f"{icon}  {text}")
        btn.setObjectName(f"nav_{section_id}")
        btn.setFixedHeight(40)
        btn.setCursor(Qt.PointingHandCursor)
        btn.setStyleSheet("""
            QPushButton {
                background-color: transparent;
                color: #b8bcc8;
                text-align: left;
                padding-left: 20px;
                border: none;
                border-radius: 4px;
                font-size: 13px;
            }
            QPushButton:hover {
                background-color: #2d3142;
                color: #ffffff;
            }
            QPushButton:checked {
                background-color: #ff6b35;
                color: #ffffff;
                font-weight: bold;
            }
        """)
        btn.setCheckable(True)
        btn.clicked.connect(lambda: self._switch_section(section_id))
        btn.section_id = section_id
        return btn
    
    def _create_content_area(self, parent_layout):
        """创建内容区域"""
        content_frame = QFrame()
        content_frame.setObjectName("contentFrame")
        content_frame.setStyleSheet("""
            QFrame#contentFrame {
                background-color: #252837;
            }
        """)
        
        content_layout = QVBoxLayout(content_frame)
        content_layout.setContentsMargins(0, 0, 0, 0)
        
        self.stacked_widget = QStackedWidget()
        
        self.overview_widget = self._create_overview_section()
        self.import_widget = self._create_import_section()
        self.history_widget = self._create_history_section()
        self.export_widget = self._create_export_section()
        self.database_widget = self._create_database_section()
        self.sources_widget = self._create_sources_section()
        self.quality_widget = self._create_quality_section()
        
        self.stacked_widget.addWidget(self.overview_widget)
        self.stacked_widget.addWidget(self.import_widget)
        self.stacked_widget.addWidget(self.history_widget)
        self.stacked_widget.addWidget(self.export_widget)
        self.stacked_widget.addWidget(self.database_widget)
        self.stacked_widget.addWidget(self.sources_widget)
        self.stacked_widget.addWidget(self.quality_widget)
        
        content_layout.addWidget(self.stacked_widget)
        
        parent_layout.addWidget(content_frame)
    
    def _switch_section(self, section_id: str):
        """切换功能模块"""
        section_map = {
            "overview": 0,
            "import": 1,
            "history": 2,
            "export": 3,
            "database": 4,
            "sources": 5,
            "quality": 6,
        }
        
        for btn in self.nav_buttons:
            btn.setChecked(btn.section_id == section_id)
        
        self.stacked_widget.setCurrentIndex(section_map.get(section_id, 0))
        
        if section_id == "overview":
            self.load_statistics()
        elif section_id == "history":
            self.load_import_history()
    
    def _create_overview_section(self) -> QWidget:
        """创建数据概览模块"""
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(20, 20, 20, 20)
        
        title = QLabel("📊 数据概览")
        title.setStyleSheet("color: #ff6b35; font-size: 20px; font-weight: bold; padding: 10px 0;")
        layout.addWidget(title)
        
        stats_grid = QGridLayout()
        stats_grid.setSpacing(15)
        
        stat_cards = [
            ("📥", "总导入次数", "--", "#4dabf7"),
            ("✅", "成功导入", "--", "#28a745"),
            ("❌", "失败次数", "--", "#dc3545"),
            ("📤", "总导出次数", "--", "#ffc107"),
            ("🗄️", "数据库数量", "--", "#17a2b8"),
            ("📈", "数据质量评分", "--", "#6f42c1"),
        ]
        
        for i, (icon, label, value, color) in enumerate(stat_cards):
            card = self._create_stat_card(icon, label, value, color)
            stats_grid.addWidget(card, i // 3, i % 3)
        
        layout.addLayout(stats_grid)
        
        recent_group = QGroupBox("最近活动")
        recent_layout = QVBoxLayout(recent_group)
        
        self.recent_list = QListWidget()
        self.recent_list.setStyleSheet("""
            QListWidget {
                background-color: #1a1d29;
                border: 1px solid #3d4152;
                border-radius: 4px;
                color: #ffffff;
                padding: 5px;
            }
            QListWidget::item {
                padding: 8px;
                border-bottom: 1px solid #3d4152;
            }
        """)
        recent_layout.addWidget(self.recent_list)
        
        layout.addWidget(recent_group)
        
        layout.addStretch()
        return widget
    
    def _create_stat_card(self, icon: str, label: str, value: str, color: str) -> QFrame:
        """创建统计卡片"""
        card = QFrame()
        card.setFixedHeight(100)
        card.setStyleSheet(f"""
            QFrame {{
                background-color: #1a1d29;
                border: 2px solid {color};
                border-radius: 8px;
                padding: 10px;
            }}
        """)
        
        layout = QVBoxLayout(card)
        layout.setSpacing(5)
        
        icon_label = QLabel(icon)
        icon_label.setStyleSheet("font-size: 24px;")
        icon_label.setAlignment(Qt.AlignCenter)
        layout.addWidget(icon_label)
        
        value_label = QLabel(value)
        value_label.setStyleSheet(f"color: {color}; font-size: 24px; font-weight: bold;")
        value_label.setAlignment(Qt.AlignCenter)
        layout.addWidget(value_label)
        
        label_widget = QLabel(label)
        label_widget.setStyleSheet("color: #b8bcc8; font-size: 12px;")
        label_widget.setAlignment(Qt.AlignCenter)
        layout.addWidget(label_widget)
        
        card.value_label = value_label
        return card
    
    def _create_import_section(self) -> QWidget:
        """创建数据导入模块（向导模式）"""
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(20, 20, 20, 20)
        
        title = QLabel("📥 数据导入")
        title.setStyleSheet("color: #ff6b35; font-size: 20px; font-weight: bold; padding: 10px 0;")
        layout.addWidget(title)
        
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet("background-color: transparent; border: none;")
        
        scroll_widget = QWidget()
        scroll_layout = QVBoxLayout(scroll_widget)
        
        data_source_group = QGroupBox("数据源选择")
        source_layout = QGridLayout(data_source_group)
        
        source_layout.addWidget(QLabel("数据类型:"), 0, 0)
        self.import_type_combo = QComboBox()
        self.import_type_combo.addItems([
            "股票数据", "债券数据", "期货数据", 
            "外汇数据", "基金数据", "宏观数据"
        ])
        source_layout.addWidget(self.import_type_combo, 0, 1)
        
        source_layout.addWidget(QLabel("数据提供商:"), 1, 0)
        self.import_provider_combo = QComboBox()
        self.import_provider_combo.addItems([
            "Tushare", "东方财富", "同花顺", "聚宽", "自定义"
        ])
        self.import_provider_combo.setToolTip(
            "当前导入走统一数据源路由，所选提供商未单独接入，不影响实际数据源")
        self.import_provider_combo.setEnabled(False)
        source_layout.addWidget(self.import_provider_combo, 1, 1)
        
        source_layout.addWidget(QLabel("API密钥:"), 2, 0)
        self.import_api_key_edit = QLineEdit()
        self.import_api_key_edit.setEchoMode(QLineEdit.Password)
        self.import_api_key_edit.setPlaceholderText("API密钥未接入（统一数据源路由，无需填写）")
        self.import_api_key_edit.setEnabled(False)
        source_layout.addWidget(self.import_api_key_edit, 2, 1)
        
        test_conn_btn = QPushButton("测试连接")
        test_conn_btn.clicked.connect(self._test_import_connection)
        source_layout.addWidget(test_conn_btn, 2, 2)
        
        scroll_layout.addWidget(data_source_group)
        
        range_group = QGroupBox("数据范围")
        range_layout = QGridLayout(range_group)
        
        range_layout.addWidget(QLabel("开始日期:"), 0, 0)
        self.import_start_date = QDateEdit()
        self.import_start_date.setDate(QDate.currentDate().addYears(-1))
        self.import_start_date.setCalendarPopup(True)
        range_layout.addWidget(self.import_start_date, 0, 1)
        
        range_layout.addWidget(QLabel("结束日期:"), 0, 2)
        self.import_end_date = QDateEdit()
        self.import_end_date.setDate(QDate.currentDate())
        self.import_end_date.setCalendarPopup(True)
        range_layout.addWidget(self.import_end_date, 0, 3)
        
        range_layout.addWidget(QLabel("股票范围:"), 1, 0)
        self.import_stock_range_combo = QComboBox()
        self.import_stock_range_combo.addItems([
            "全部A股", "沪深300", "中证500", "创业板", "自定义列表"
        ])
        range_layout.addWidget(self.import_stock_range_combo, 1, 1)

        range_layout.addWidget(QLabel("自定义代码:"), 2, 0)
        self.import_custom_codes_edit = QLineEdit()
        self.import_custom_codes_edit.setPlaceholderText(
            "股票范围选「自定义列表」时填写，如 000001,600519")
        range_layout.addWidget(self.import_custom_codes_edit, 2, 1, 1, 3)
        
        scroll_layout.addWidget(range_group)
        
        options_group = QGroupBox("导入选项")
        options_layout = QVBoxLayout(options_group)
        
        self.import_cache_cb = QCheckBox("跳过已存在数据")
        self.import_cache_cb.setChecked(True)
        options_layout.addWidget(self.import_cache_cb)
        
        self.import_compress_cb = QCheckBox("启用数据压缩（未接入）")
        self.import_compress_cb.setEnabled(False)
        options_layout.addWidget(self.import_compress_cb)
        
        self.import_validate_cb = QCheckBox("启用数据验证（导入自带，始终开启）")
        self.import_validate_cb.setChecked(True)
        self.import_validate_cb.setEnabled(False)
        options_layout.addWidget(self.import_validate_cb)
        
        scroll_layout.addWidget(options_group)
        
        scroll.setWidget(scroll_widget)
        layout.addWidget(scroll, 1)
        
        progress_group = QGroupBox("导入进度")
        progress_layout = QVBoxLayout(progress_group)
        
        self.import_progress_bar = QProgressBar()
        self.import_progress_bar.setVisible(False)
        progress_layout.addWidget(self.import_progress_bar)
        
        self.import_progress_label = QLabel("准备就绪")
        progress_layout.addWidget(self.import_progress_label)
        
        layout.addWidget(progress_group)
        
        button_layout = QHBoxLayout()
        start_import_btn = QPushButton("🚀 开始导入")
        start_import_btn.setStyleSheet("""
            QPushButton {
                background-color: #28a745;
                color: white;
                border: none;
                padding: 10px 20px;
                border-radius: 4px;
                font-weight: bold;
                font-size: 14px;
            }
            QPushButton:hover {
                background-color: #218838;
            }
        """)
        start_import_btn.clicked.connect(self._start_import)
        button_layout.addWidget(start_import_btn)
        
        button_layout.addStretch()
        layout.addLayout(button_layout)
        
        return widget
    
    def _create_history_section(self) -> QWidget:
        """创建导入历史模块"""
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(20, 20, 20, 20)
        
        title = QLabel("📜 导入历史")
        title.setStyleSheet("color: #ff6b35; font-size: 20px; font-weight: bold; padding: 10px 0;")
        layout.addWidget(title)
        
        filter_layout = QHBoxLayout()
        
        filter_layout.addWidget(QLabel("任务状态:"))
        self.history_status_filter = QComboBox()
        self.history_status_filter.addItems(["全部", "成功", "失败", "运行中", "已取消"])
        self.history_status_filter.currentTextChanged.connect(self._filter_history)
        filter_layout.addWidget(self.history_status_filter)
        
        filter_layout.addWidget(QLabel("任务名称:"))
        self.history_name_filter = QLineEdit()
        self.history_name_filter.setPlaceholderText("输入任务名称搜索...")
        self.history_name_filter.textChanged.connect(self._filter_history)
        filter_layout.addWidget(self.history_name_filter)
        
        filter_layout.addStretch()
        layout.addLayout(filter_layout)
        
        self.history_table = QTableWidget()
        self.history_table.setColumnCount(8)
        self.history_table.setHorizontalHeaderLabels([
            "任务名称", "开始时间", "结束时间", "耗时", "状态", 
            "成功数", "失败数", "总记录数"
        ])
        
        header = self.history_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.Stretch)
        for i in range(1, 8):
            header.setSectionResizeMode(i, QHeaderView.ResizeToContents)
        
        self.history_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.history_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.history_table.setAlternatingRowColors(True)
        self.history_table.setStyleSheet("""
            QTableWidget {
                background-color: #1a1d29;
                alternate-background-color: #2d3142;
                gridline-color: #3d4152;
                color: #ffffff;
                border: 1px solid #3d4152;
                border-radius: 4px;
            }
            QHeaderView::section {
                background-color: #252837;
                color: #ffffff;
                border: 1px solid #3d4152;
                padding: 8px;
            }
        """)
        layout.addWidget(self.history_table)
        
        self.history_stats_label = QLabel()
        self.history_stats_label.setStyleSheet("color: #b8bcc8; padding: 10px; background-color: #1a1d29; border-radius: 4px;")
        layout.addWidget(self.history_stats_label)
        
        button_layout = QHBoxLayout()
        
        refresh_btn = QPushButton("🔄 刷新")
        refresh_btn.clicked.connect(self.load_import_history)
        button_layout.addWidget(refresh_btn)
        
        clear_btn = QPushButton("🗑️ 清除历史")
        clear_btn.clicked.connect(self._clear_import_history)
        button_layout.addWidget(clear_btn)
        
        button_layout.addStretch()
        layout.addLayout(button_layout)
        
        return widget
    
    def _create_export_section(self) -> QWidget:
        """创建数据导出模块"""
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(20, 20, 20, 20)
        
        title = QLabel("📤 数据导出")
        title.setStyleSheet("color: #ff6b35; font-size: 20px; font-weight: bold; padding: 10px 0;")
        layout.addWidget(title)
        
        tab_widget = QTabWidget()
        tab_widget.setStyleSheet("""
            QTabWidget::pane {
                border: 1px solid #3d4152;
                background-color: #1a1d29;
                border-radius: 4px;
            }
            QTabBar::tab {
                background-color: #2d3142;
                color: #b8bcc8;
                padding: 8px 16px;
                border: 1px solid #3d4152;
                border-bottom: none;
                border-top-left-radius: 4px;
                border-top-right-radius: 4px;
            }
            QTabBar::tab:selected {
                background-color: #ff6b35;
                color: #ffffff;
                font-weight: bold;
            }
        """)
        
        basic_tab = self._create_basic_export_tab()
        advanced_tab = self._create_advanced_export_tab()
        
        tab_widget.addTab(basic_tab, "基础导出")
        tab_widget.addTab(advanced_tab, "高级导出")
        
        layout.addWidget(tab_widget)
        
        return widget
    
    def _create_basic_export_tab(self) -> QWidget:
        """创建基础导出标签页"""
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(10, 10, 10, 10)
        
        settings_group = QGroupBox("导出设置")
        settings_layout = QGridLayout(settings_group)
        
        settings_layout.addWidget(QLabel("导出格式:"), 0, 0)
        self.basic_format_combo = QComboBox()
        self.basic_format_combo.addItems(["Excel (.xlsx)", "CSV (.csv)"])
        settings_layout.addWidget(self.basic_format_combo, 0, 1)
        
        settings_layout.addWidget(QLabel("开始日期:"), 1, 0)
        self.basic_start_date = QDateEdit()
        self.basic_start_date.setDate(QDate.currentDate().addYears(-1))
        self.basic_start_date.setCalendarPopup(True)
        settings_layout.addWidget(self.basic_start_date, 1, 1)
        
        settings_layout.addWidget(QLabel("结束日期:"), 1, 2)
        self.basic_end_date = QDateEdit()
        self.basic_end_date.setDate(QDate.currentDate())
        self.basic_end_date.setCalendarPopup(True)
        settings_layout.addWidget(self.basic_end_date, 1, 3)
        
        settings_layout.addWidget(QLabel("股票代码:"), 2, 0)
        self.basic_codes_edit = QLineEdit()
        self.basic_codes_edit.setPlaceholderText("必填，如 000001,600519（逗号分隔）")
        settings_layout.addWidget(self.basic_codes_edit, 2, 1, 1, 3)

        settings_layout.addWidget(QLabel("包含数据:"), 3, 0)
        data_layout = QHBoxLayout()
        self.basic_kline_cb = QCheckBox("K线数据")
        self.basic_kline_cb.setChecked(True)
        data_layout.addWidget(self.basic_kline_cb)
        self.basic_volume_cb = QCheckBox("成交量")
        self.basic_volume_cb.setChecked(True)
        data_layout.addWidget(self.basic_volume_cb)
        self.basic_indicators_cb = QCheckBox("技术指标")
        data_layout.addWidget(self.basic_indicators_cb)
        settings_layout.addLayout(data_layout, 3, 1, 1, 3)
        
        layout.addWidget(settings_group)
        
        file_group = QGroupBox("保存位置")
        file_layout = QHBoxLayout(file_group)
        
        self.basic_file_path_edit = QLineEdit()
        self.basic_file_path_edit.setPlaceholderText("选择保存位置...")
        file_layout.addWidget(self.basic_file_path_edit)
        
        browse_btn = QPushButton("浏览...")
        browse_btn.clicked.connect(self._browse_basic_export_path)
        file_layout.addWidget(browse_btn)
        
        layout.addWidget(file_group)
        
        button_layout = QHBoxLayout()
        start_export_btn = QPushButton("🚀 开始导出")
        start_export_btn.setStyleSheet("""
            QPushButton {
                background-color: #28a745;
                color: white;
                border: none;
                padding: 10px 20px;
                border-radius: 4px;
                font-weight: bold;
                font-size: 14px;
            }
            QPushButton:hover {
                background-color: #218838;
            }
        """)
        start_export_btn.clicked.connect(self._start_basic_export)
        button_layout.addWidget(start_export_btn)
        button_layout.addStretch()
        layout.addLayout(button_layout)
        
        layout.addStretch()
        return widget
    
    def _create_advanced_export_tab(self) -> QWidget:
        """创建高级导出标签页"""
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(10, 10, 10, 10)
        
        format_group = QGroupBox("导出格式")
        format_layout = QGridLayout(format_group)
        
        format_layout.addWidget(QLabel("文件格式:"), 0, 0)
        self.advanced_format_combo = QComboBox()
        self.advanced_format_combo.addItems(['Excel', 'CSV', 'JSON', 'Parquet'])
        format_layout.addWidget(self.advanced_format_combo, 0, 1)
        
        format_layout.addWidget(QLabel("文件路径:"), 1, 0)
        self.advanced_file_path_edit = QLineEdit()
        format_layout.addWidget(self.advanced_file_path_edit, 1, 1)
        
        browse_btn = QPushButton("浏览...")
        browse_btn.clicked.connect(self._browse_advanced_export_path)
        format_layout.addWidget(browse_btn, 1, 2)
        
        layout.addWidget(format_group)
        
        options_group = QGroupBox("高级选项")
        options_layout = QGridLayout(options_group)
        
        self.advanced_index_cb = QCheckBox("包含索引")
        options_layout.addWidget(self.advanced_index_cb, 0, 0)
        
        self.advanced_header_cb = QCheckBox("包含列标题")
        self.advanced_header_cb.setChecked(True)
        options_layout.addWidget(self.advanced_header_cb, 0, 1)
        
        options_layout.addWidget(QLabel("行数限制:"), 1, 0)
        self.advanced_row_limit_spin = QSpinBox()
        self.advanced_row_limit_spin.setRange(0, 1000000)
        self.advanced_row_limit_spin.setValue(0)
        self.advanced_row_limit_spin.setSpecialValueText("无限制")
        options_layout.addWidget(self.advanced_row_limit_spin, 1, 1)

        options_layout.addWidget(QLabel("股票代码:"), 2, 0)
        self.advanced_codes_edit = QLineEdit()
        self.advanced_codes_edit.setPlaceholderText("必填，如 000001,600519（逗号分隔）")
        options_layout.addWidget(self.advanced_codes_edit, 2, 1)
        
        layout.addWidget(options_group)
        
        button_layout = QHBoxLayout()
        start_export_btn = QPushButton("🚀 开始导出")
        start_export_btn.setStyleSheet("""
            QPushButton {
                background-color: #28a745;
                color: white;
                border: none;
                padding: 10px 20px;
                border-radius: 4px;
                font-weight: bold;
                font-size: 14px;
            }
            QPushButton:hover {
                background-color: #218838;
            }
        """)
        start_export_btn.clicked.connect(self._start_advanced_export)
        button_layout.addWidget(start_export_btn)
        button_layout.addStretch()
        layout.addLayout(button_layout)
        
        layout.addStretch()
        return widget
    
    def _create_database_section(self) -> QWidget:
        """创建数据库管理模块"""
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(20, 20, 20, 20)
        
        title = QLabel("🗄️ 数据库管理")
        title.setStyleSheet("color: #ff6b35; font-size: 20px; font-weight: bold; padding: 10px 0;")
        layout.addWidget(title)
        
        button_layout = QHBoxLayout()
        
        scan_btn = QPushButton("🔍 扫描数据库")
        scan_btn.clicked.connect(self._scan_databases)
        self._scan_db_btn = scan_btn
        button_layout.addWidget(scan_btn)
        
        backup_btn = QPushButton("💾 备份数据库")
        backup_btn.clicked.connect(self._backup_database)
        self._backup_db_btn = backup_btn
        button_layout.addWidget(backup_btn)
        
        optimize_btn = QPushButton("⚡ 优化数据库")
        optimize_btn.clicked.connect(self._optimize_database)
        self._optimize_db_btn = optimize_btn
        button_layout.addWidget(optimize_btn)
        
        cleanup_btn = QPushButton("🧹 清理数据")
        cleanup_btn.clicked.connect(self._cleanup_database)
        self._cleanup_db_btn = cleanup_btn
        button_layout.addWidget(cleanup_btn)
        
        button_layout.addStretch()
        layout.addLayout(button_layout)
        
        db_list_group = QGroupBox("已发现的数据库")
        db_list_layout = QVBoxLayout(db_list_group)
        
        self.db_list_widget = QListWidget()
        self.db_list_widget.setStyleSheet("""
            QListWidget {
                background-color: #1a1d29;
                border: 1px solid #3d4152;
                border-radius: 4px;
                color: #ffffff;
            }
            QListWidget::item {
                padding: 8px;
                border-bottom: 1px solid #3d4152;
            }
        """)
        db_list_layout.addWidget(self.db_list_widget)
        
        layout.addWidget(db_list_group)
        
        progress_group = QGroupBox("操作进度")
        progress_layout = QVBoxLayout(progress_group)
        
        self.db_progress_bar = QProgressBar()
        self.db_progress_bar.setVisible(False)
        progress_layout.addWidget(self.db_progress_bar)
        
        self.db_progress_label = QLabel("准备就绪")
        progress_layout.addWidget(self.db_progress_label)
        
        layout.addWidget(progress_group)
        
        return widget
    
    def _create_sources_section(self) -> QWidget:
        """创建数据源管理模块"""
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(20, 20, 20, 20)
        
        title = QLabel("🔗 数据源管理")
        title.setStyleSheet("color: #ff6b35; font-size: 20px; font-weight: bold; padding: 10px 0;")
        layout.addWidget(title)
        
        button_layout = QHBoxLayout()
        
        add_source_btn = QPushButton("➕ 添加数据源")
        add_source_btn.clicked.connect(self._add_data_source)
        self._add_source_btn = add_source_btn
        button_layout.addWidget(add_source_btn)
        
        edit_source_btn = QPushButton("✏️ 编辑数据源")
        edit_source_btn.clicked.connect(self._edit_data_source)
        self._edit_source_btn = edit_source_btn
        button_layout.addWidget(edit_source_btn)
        
        delete_source_btn = QPushButton("🗑️ 删除数据源")
        delete_source_btn.clicked.connect(self._delete_data_source)
        self._delete_source_btn = delete_source_btn
        button_layout.addWidget(delete_source_btn)
        
        test_source_btn = QPushButton("🧪 测试连接")
        test_source_btn.clicked.connect(self._test_data_source)
        self._test_source_btn = test_source_btn
        button_layout.addWidget(test_source_btn)
        
        button_layout.addStretch()
        layout.addLayout(button_layout)
        
        self.sources_table = QTableWidget()
        self.sources_table.setColumnCount(5)
        self.sources_table.setHorizontalHeaderLabels([
            "数据源名称", "类型", "提供商", "状态", "最后更新"
        ])
        
        header = self.sources_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.Stretch)
        for i in range(1, 5):
            header.setSectionResizeMode(i, QHeaderView.ResizeToContents)
        
        self.sources_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.sources_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.sources_table.setAlternatingRowColors(True)
        self.sources_table.setStyleSheet("""
            QTableWidget {
                background-color: #1a1d29;
                alternate-background-color: #2d3142;
                gridline-color: #3d4152;
                color: #ffffff;
                border: 1px solid #3d4152;
                border-radius: 4px;
            }
            QHeaderView::section {
                background-color: #252837;
                color: #ffffff;
                border: 1px solid #3d4152;
                padding: 8px;
            }
        """)
        layout.addWidget(self.sources_table)
        
        self._load_data_sources()
        
        return widget
    
    def _create_quality_section(self) -> QWidget:
        """创建数据质量监控模块"""
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(20, 20, 20, 20)
        
        title = QLabel("📈 数据质量")
        title.setStyleSheet("color: #ff6b35; font-size: 20px; font-weight: bold; padding: 10px 0;")
        layout.addWidget(title)
        
        button_layout = QHBoxLayout()
        
        check_quality_btn = QPushButton("🔍 检查数据质量")
        check_quality_btn.clicked.connect(self._check_data_quality)
        button_layout.addWidget(check_quality_btn)
        
        fix_issues_btn = QPushButton("🔧 修复数据问题")
        fix_issues_btn.clicked.connect(self._fix_data_issues)
        self._fix_issues_btn = fix_issues_btn
        button_layout.addWidget(fix_issues_btn)
        
        button_layout.addStretch()
        layout.addLayout(button_layout)
        
        quality_group = QGroupBox("数据质量报告")
        quality_layout = QVBoxLayout(quality_group)
        
        self.quality_progress = QProgressBar()
        self.quality_progress.setFormat("数据质量评分: %p%")
        self.quality_progress.setValue(0)
        self.quality_progress.setStyleSheet("""
            QProgressBar {
                border: 2px solid #3d4152;
                border-radius: 5px;
                text-align: center;
                color: #ffffff;
                background-color: #1a1d29;
            }
            QProgressBar::chunk {
                background-color: #28a745;
                border-radius: 3px;
            }
        """)
        quality_layout.addWidget(self.quality_progress)
        
        self.quality_table = QTableWidget()
        self.quality_table.setColumnCount(4)
        self.quality_table.setHorizontalHeaderLabels([
            "检查项", "状态", "问题数", "详情"
        ])
        
        header = self.quality_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.Stretch)
        for i in range(1, 4):
            header.setSectionResizeMode(i, QHeaderView.ResizeToContents)
        
        self.quality_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.quality_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.quality_table.setAlternatingRowColors(True)
        self.quality_table.setStyleSheet("""
            QTableWidget {
                background-color: #1a1d29;
                alternate-background-color: #2d3142;
                gridline-color: #3d4152;
                color: #ffffff;
                border: 1px solid #3d4152;
                border-radius: 4px;
            }
            QHeaderView::section {
                background-color: #252837;
                color: #ffffff;
                border: 1px solid #3d4152;
                padding: 8px;
            }
        """)
        quality_layout.addWidget(self.quality_table)
        
        layout.addWidget(quality_group)
        
        return widget
    
    def _test_import_connection(self):
        QMessageBox.information(
            self, "连接测试",
            "当前导入走统一数据源路由，提供商单独连接测试未接入；"
            "实际可用性以导入结果为准。")

    def _start_import(self):
        """开始数据导入（透传UI配置到真实导入线程）"""
        self.import_progress_bar.setVisible(True)
        self.import_progress_bar.setValue(0)
        self.import_progress_label.setText("正在初始化导入任务...")

        import_config = {
            'data_type': self.import_type_combo.currentText(),
            'start_date': self.import_start_date.date().toString("yyyy-MM-dd"),
            'end_date': self.import_end_date.date().toString("yyyy-MM-dd"),
            'stock_range': self.import_stock_range_combo.currentText(),
            'custom_codes': self.import_custom_codes_edit.text().strip(),
            'skip_existing': self.import_cache_cb.isChecked(),
            'freq': 'D',
        }

        self.import_thread = DataImportThread(import_config)
        self.import_thread.progress_updated.connect(self._on_import_progress)
        self.import_thread.import_completed.connect(self._on_import_completed)
        self.import_thread.import_failed.connect(self._on_import_failed)
        self.import_thread.start()

    def _on_import_progress(self, progress: int, message: str):
        """导入进度更新"""
        self.import_progress_bar.setValue(progress)
        self.import_progress_label.setText(message)
    
    def _on_import_completed(self, message: str):
        """导入完成"""
        self.import_progress_bar.setVisible(False)
        self.import_progress_label.setText("导入完成")
        QMessageBox.information(self, "导入成功", message)
        self.data_imported.emit({})
    
    def _on_import_failed(self, error: str):
        """导入失败"""
        self.import_progress_bar.setVisible(False)
        self.import_progress_label.setText("导入失败")
        show_user_error(self, "导入失败", error, context='导入失败:', level='critical')
    
    def load_import_history(self):
        self.history_table.setRowCount(0)
        try:
            from core.importdata.import_config_manager import ImportConfigManager
            config_manager = ImportConfigManager()
            history_records = config_manager.get_history(limit=200)

            self._history_records = history_records
            self._filter_history()
        except Exception as e:
            logger.warning(f"加载导入历史失败: {e}")
            self.history_stats_label.setText("📈 统计：加载失败 | 共 -- 条记录")
    
    def _filter_history(self):
        self.history_table.setRowCount(0)

        records = getattr(self, '_history_records', [])
        if not records:
            self.history_stats_label.setText("📈 统计：共 0 条记录 | 成功 0 | 失败 0 | 成功率 0.0%")
            return

        status_filter = self.history_status_filter.currentText()
        name_filter = self.history_name_filter.text().strip().lower()

        filtered_records = records
        if status_filter != "全部":
            status_map = {
                "成功": "completed",
                "失败": "failed",
                "运行中": "running",
                "已取消": "cancelled",
            }
            mapped_status = status_map.get(status_filter, "")
            filtered_records = [r for r in filtered_records if r.get('status', '') == mapped_status]

        if name_filter:
            filtered_records = [r for r in filtered_records
                                if name_filter in str(r.get('task_id', '')).lower()
                                or name_filter in str(r.get('id', '')).lower()]

        total_success = sum(1 for r in records if r.get('status') == 'completed')
        total_failed = sum(1 for r in records if r.get('status') == 'failed')
        success_rate = (total_success / len(records) * 100) if records else 0
        self.history_stats_label.setText(
            f"📈 统计：共 {len(records)} 条记录 | 成功 {total_success} | 失败 {total_failed} | 成功率 {success_rate:.1f}%"
        )

        for record in filtered_records:
            row = self.history_table.rowCount()
            self.history_table.insertRow(row)
            self.history_table.setItem(row, 0, QTableWidgetItem(str(record.get('task_id', ''))[:30]))
            self.history_table.setItem(row, 1, QTableWidgetItem(str(record.get('start_time', ''))[:19]))
            self.history_table.setItem(row, 2, QTableWidgetItem(str(record.get('end_time', ''))[:19]))
            self.history_table.setItem(row, 3, QTableWidgetItem(str(record.get('elapsed', ''))))
            self.history_table.setItem(row, 4, QTableWidgetItem(str(record.get('status', ''))))
            self.history_table.setItem(row, 5, QTableWidgetItem(_count_display(record.get('imported_records'))))
            self.history_table.setItem(row, 6, QTableWidgetItem(_count_display(record.get('error_count'))))
            self.history_table.setItem(row, 7, QTableWidgetItem(_count_display(record.get('total_records'))))
    
    def _clear_import_history(self):
        """清除导入历史（真实删除 import_history 表记录）"""
        reply = QMessageBox.question(
            self,
            "确认清除",
            "确定要清除所有历史记录吗？\n此操作不可恢复。",
            QMessageBox.Yes | QMessageBox.No
        )
        if reply != QMessageBox.Yes:
            return
        try:
            from core.importdata.import_config_manager import ImportConfigManager
            deleted = ImportConfigManager().clear_history()
            if _strict_count(deleted) is None:
                raise ValueError(f'清除回执计数非法: {deleted!r}')
        except Exception as e:
            logger.error(f"清除导入历史失败: {e}")
            show_user_error(self, "清除失败", e, context='清除导入历史失败:', level='critical')
            return
        self.load_import_history()
        QMessageBox.information(self, "清除完成", f"已清除 {deleted} 条导入历史记录")

    def _on_data_imported(self, data: dict):
        self.load_statistics()
        self.load_import_history()
    
    def _on_data_exported(self, file_path: str):
        self.recent_list.insertItem(0, f"📤 数据已导出: {file_path}")
        self.load_statistics()
    
    def _on_database_updated(self, action: str):
        self.recent_list.insertItem(0, f"🗄️ 数据库操作: {action}")
        self.load_statistics()
    
    def _browse_basic_export_path(self):
        """浏览基础导出保存路径"""
        file_path, _ = QFileDialog.getSaveFileName(
            self, "保存数据",
            f"export_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx",
            "Excel文件 (*.xlsx);;CSV文件 (*.csv);;所有文件 (*)"
        )
        if file_path:
            self.basic_file_path_edit.setText(file_path)
    
    def _browse_advanced_export_path(self):
        """浏览高级导出保存路径"""
        format_name = self.advanced_format_combo.currentText()
        extensions = {
            'Excel': '*.xlsx',
            'CSV': '*.csv',
            'JSON': '*.json',
            'Parquet': '*.parquet'
        }
        file_path, _ = QFileDialog.getSaveFileName(
            self, f"保存{format_name}文件",
            f"export_{datetime.now().strftime('%Y%m%d_%H%M%S')}.{extensions[format_name][2:]}",
            f"{format_name} 文件 ({extensions[format_name]})"
        )
        if file_path:
            self.advanced_file_path_edit.setText(file_path)
    
    def _collect_export_data(self, codes, start_date=None, end_date=None, count=250):
        """按用户输入代码用 get_real_kdata 取真实K线；无数据返回空表。"""
        import pandas as pd
        from core.real_data_provider import get_real_data_provider
        provider = get_real_data_provider()
        frames, errors = [], []
        for code in codes:
            try:
                df = provider.get_real_kdata(
                    code, start_date=start_date, end_date=end_date, count=count)
                if df is not None and not df.empty:
                    _at = dict(getattr(df, 'attrs', {}) or {})
                    if _at.get('error') or strict_bool(_at.get('degraded')) or strict_bool(_at.get('partial')):
                        errors.append(f"{code}: 数据降级/错误 {_at.get('error') or 'degraded'}")
                        continue
                    from core.symbol_identity import symbols_match as _sm
                    _id_bad = any(_c in df.columns and any(not _sm(str(v), code) for v in df[_c])
                                  for _c in ('code','symbol','stock_code','ts_code'))
                    if _id_bad:
                        errors.append(f"{code}: 身份列错票拒绝导出")
                        continue
                    df = df.copy()
                    if 'code' not in df.columns:
                        df.insert(0, 'code', code)
                    frames.append(df)
                else:
                    errors.append(f"{code}: 无数据")
            except Exception as e:
                errors.append(f"{code}: {e}")
        if errors:
            logger.warning(f"导出取数部分失败: {errors}")
        if not frames:
            return pd.DataFrame(), errors
        return pd.concat(frames, ignore_index=True), errors

    def _launch_export(self, export_config, errors=None):
        # 格式与扩展名错配拦截,不把xlsx写进.csv报成功
        _ext = {'Excel': '.xlsx', 'CSV': '.csv', 'JSON': '.json', 'Parquet': '.parquet'}.get(export_config.get('format'))
        if _ext and not str(export_config.get('file_path','')).lower().endswith(_ext):
            QMessageBox.warning(self, "格式不匹配", f"导出格式{export_config.get('format')}与文件扩展名不符(应为{_ext}),请修正路径或格式")
            return False
        self.export_thread = DataExportThread(export_config)
        def _done(path, _err=list(errors or [])):
            self.data_exported.emit(path)
            if _err:
                QMessageBox.warning(self, "导出部分完成", f"已导出: {path}\n以下代码无数据/失败:\n" + "\n".join(_err))
        self.export_thread.export_completed.connect(_done)
        self.export_thread.export_failed.connect(
            lambda err: show_user_error(
                self, "导出失败", err, context='导出失败:', level='critical'))
        self.export_thread.start()

    def _start_basic_export(self):
        file_path = self.basic_file_path_edit.text().strip()
        if not file_path:
            QMessageBox.warning(self, "提示", "请选择保存位置")
            return
        codes = _parse_stock_codes(self.basic_codes_edit.text())
        if not codes:
            QMessageBox.warning(self, "提示", "请填写要导出的股票代码（不使用默认股票）")
            return
        if self.basic_indicators_cb.isChecked():
            QMessageBox.warning(self, "提示", "技术指标导出未接入，请取消勾选后再导出")
            return
        if not self.basic_kline_cb.isChecked() and not self.basic_volume_cb.isChecked():
            QMessageBox.warning(self, "提示", "请至少勾选K线数据或成交量")
            return
        try:
            export_data, errors = self._collect_export_data(
                codes,
                start_date=self.basic_start_date.date().toString("yyyy-MM-dd"),
                end_date=self.basic_end_date.date().toString("yyyy-MM-dd"),
            )
            if export_data.empty:
                QMessageBox.warning(
                    self, "导出失败",
                    "没有可导出的数据" + (f"（{'; '.join(errors)}）" if errors else ""))
                return
            if not self.basic_volume_cb.isChecked() and 'volume' in export_data.columns:
                export_data = export_data.drop(columns=['volume'])
            if not self.basic_kline_cb.isChecked():
                keep = [c for c in ('code', 'datetime', 'date', 'volume')
                        if c in export_data.columns]
                export_data = export_data[keep]
            fmt_text = self.basic_format_combo.currentText()
            export_format = 'Excel' if fmt_text.startswith('Excel') else 'CSV'
            self._launch_export({
                'format': export_format,
                'file_path': file_path,
                'data': export_data,
            }, errors=errors)
        except Exception as e:
            logger.warning(f"基础导出失败: {e}")
            show_user_error(self, "导出失败", e, context='导出失败:', level='warning')

    def _start_advanced_export(self):
        file_path = self.advanced_file_path_edit.text().strip()
        if not file_path:
            QMessageBox.warning(self, "提示", "请选择保存位置")
            return
        codes = _parse_stock_codes(self.advanced_codes_edit.text())
        if not codes:
            QMessageBox.warning(self, "提示", "请填写要导出的股票代码（不使用默认股票）")
            return
        try:
            row_limit = self.advanced_row_limit_spin.value()
            export_data, errors = self._collect_export_data(
                codes, count=row_limit if row_limit > 0 else 250)
            if export_data.empty:
                QMessageBox.warning(
                    self, "导出失败",
                    "没有可导出的数据" + (f"（{'; '.join(errors)}）" if errors else ""))
                return
            self._launch_export({
                'format': self.advanced_format_combo.currentText(),
                'file_path': file_path,
                'data': export_data,
                'include_index': self.advanced_index_cb.isChecked(),
                'include_header': self.advanced_header_cb.isChecked(),
                'row_limit': row_limit,
            }, errors=errors)
        except Exception as e:
            logger.warning(f"高级导出失败: {e}")
            show_user_error(self, "导出失败", e, context='导出失败:', level='warning')

    def _scan_databases(self):
        self.db_progress_bar.setVisible(True)
        self.db_progress_bar.setValue(0)
        self.db_progress_label.setText("正在扫描数据库...")
        self.db_list_widget.clear()
        try:
            data_dir = Path("data")
            if not data_dir.exists():
                self.db_progress_bar.setValue(100)
                self.db_progress_label.setText("未找到data目录")
                return

            db_files = list(data_dir.rglob("*.duckdb")) + list(data_dir.rglob("*.sqlite"))
            db_files = list(dict.fromkeys(db_files))
            self.db_progress_bar.setValue(20)

            if not db_files:
                self.db_progress_bar.setValue(100)
                self.db_progress_label.setText("未发现数据库文件")
                return

            _scan_ok = 0
            for idx, db_path in enumerate(db_files):
                try:
                    file_size = db_path.stat().st_size
                    size_mb = file_size / (1024 * 1024)
                    relative_path = db_path.resolve().relative_to(Path.cwd().resolve()) if db_path.resolve().is_relative_to(Path.cwd().resolve()) else db_path
                    self.db_list_widget.addItem(
                        f"📁 {relative_path} ({size_mb:.1f} MB)"
                    )
                    _scan_ok += 1
                    progress = 20 + int(80 * (idx + 1) / len(db_files))
                    self.db_progress_bar.setValue(progress)
                except Exception:
                    pass

            self.db_progress_bar.setValue(100)
            _scan_failed = len(db_files) - _scan_ok
            if _scan_failed:
                self.db_progress_label.setText(f"扫描完成，发现 {len(db_files)} 个，成功读取 {_scan_ok} 个（{_scan_failed} 个失败）")
                self.database_updated.emit(f"数据库扫描部分完成: {_scan_ok}/{len(db_files)}")
            else:
                self.db_progress_label.setText(f"扫描完成，发现 {len(db_files)} 个数据库文件")
                self.database_updated.emit("数据库扫描完成")
        except Exception as e:
            logger.warning(f"扫描数据库失败: {e}")
            self.db_progress_bar.setValue(0)
            self.db_progress_label.setText(f"扫描失败: {e}")
    
    def _backup_database(self):
        """备份数据库"""
        try:
            from core.containers import get_service_container
            from core.services.database_service import DatabaseService

            container = get_service_container()
            if not container.is_registered(DatabaseService):
                QMessageBox.warning(self, "备份数据库", "数据库服务未初始化，无法执行备份")
                return

            db_service = container.resolve(DatabaseService)
            r = db_service.backup_now()
            def _cnt(_k):
                # 缺字段=未知(None),不默认0假报完成(iter221B)
                if not isinstance(r, dict) or _k not in r:
                    return None
                _v = r[_k]
                return _v if isinstance(_v, int) and not isinstance(_v, bool) and _v >= 0 else None
            if _cnt("ok") is None or _cnt("failed") is None or _cnt("missing") is None:
                QMessageBox.warning(self, "备份数据库", f"备份回执不完整/计数未知,降级未报完成: {r!r}"); return
            r = {**r, "ok": _cnt("ok"), "failed": _cnt("failed"), "missing": _cnt("missing")}
            if r.get("ok") and not r.get("failed") and not r.get("missing"):
                QMessageBox.information(self, "备份数据库",
                    f"备份完成: 成功{r['ok']}池")
            elif r.get("ok"):
                QMessageBox.warning(self, "备份数据库",
                    f"备份部分完成: 成功{r['ok']}池, 失败{r.get('failed',0)}池, 源缺失{r.get('missing',0)}池, 请查看日志")
            else:
                QMessageBox.warning(self, "备份数据库",
                    f"未备份任何数据库: 失败{r.get('failed',0)}池, 源缺失{r.get('missing',0)}池")
        except Exception as e:
            logger.error(f"备份数据库失败: {e}")
            show_user_error(self, "备份数据库", e, context='备份数据库失败:', level='warning')

    def _optimize_database(self):
        """优化数据库"""
        try:
            from core.containers import get_service_container
            from core.services.database_service import DatabaseService

            container = get_service_container()
            if not container.is_registered(DatabaseService):
                QMessageBox.warning(self, "优化数据库", "数据库服务未初始化，无法执行优化")
                return

            db_service = container.resolve(DatabaseService)
            r = db_service.optimize_now()
            def _cnt2(_k):
                if not isinstance(r, dict) or _k not in r:
                    return None
                _v = r[_k]
                return _v if isinstance(_v, int) and not isinstance(_v, bool) and _v >= 0 else None
            if _cnt2("ok") is None or _cnt2("failed") is None or _cnt2("skipped") is None:
                QMessageBox.warning(self, "优化数据库", f"优化回执不完整/计数未知,降级未报完成: {r!r}"); return
            r = {**r, "ok": _cnt2("ok"), "failed": _cnt2("failed"), "skipped": _cnt2("skipped")}
            if r.get("ok") and not r.get("failed"):
                QMessageBox.information(self, "优化数据库",
                    f"WAL检查点完成: 成功{r['ok']}池, 失败{r.get('failed',0)}池, 非SQLite跳过{r.get('skipped',0)}池")
            elif r.get("ok"):
                QMessageBox.warning(self, "优化数据库",
                    f"WAL检查点部分完成: 成功{r['ok']}池, 失败{r.get('failed',0)}池, 非SQLite跳过{r.get('skipped',0)}池")
            else:
                QMessageBox.warning(self, "优化数据库",
                    f"未执行检查点: 失败{r.get('failed',0)}池, 非SQLite跳过{r.get('skipped',0)}池")
        except Exception as e:
            logger.error(f"优化数据库失败: {e}")
            show_user_error(self, "优化数据库", e, context='优化数据库失败:', level='warning')

    def _cleanup_database(self):
        """清理数据库"""
        try:
            from core.importdata.task_status_manager import get_task_status_manager
            manager = get_task_status_manager()
            removed_count = manager.cleanup_finished_tasks(older_than_hours=24)
            if not isinstance(removed_count,int) or isinstance(removed_count,bool) or removed_count < 0:
                QMessageBox.warning(self, "清理数据库", "清理失败或持久化降级，未报完成")
            else:
                QMessageBox.information(self, "清理数据库", f"清理完成，共清理 {removed_count} 个历史任务")
        except Exception as e:
            logger.error(f"清理数据库失败: {e}")
            show_user_error(self, "清理数据库", e, context='清理数据库失败:', level='warning')

    def _load_data_sources(self):
        self.sources_table.setRowCount(0)
        try:
            from core.importdata.import_config_manager import ImportConfigManager
            config_manager = ImportConfigManager()
            sources = config_manager.get_all_data_sources()

            for name, source in sources.items():
                row = self.sources_table.rowCount()
                self.sources_table.insertRow(row)
                self.sources_table.setItem(row, 0, QTableWidgetItem(name))
                self.sources_table.setItem(row, 1, QTableWidgetItem(source.source_type or "-"))
                self.sources_table.setItem(row, 2, QTableWidgetItem(source.provider or "-"))
                self.sources_table.setItem(row, 3, QTableWidgetItem("启用" if source.enabled else "禁用"))
                self.sources_table.setItem(row, 4, QTableWidgetItem(source.updated_at[:10] if source.updated_at else "-"))
        except Exception as e:
            logger.warning(f"加载数据源列表失败: {e}")
    
    def _add_data_source(self):
        """添加数据源"""
        try:
            from core.importdata.import_config_manager import ImportConfigManager, DataSourceConfig

            name, ok = QInputDialog.getText(self, "添加数据源", "请输入数据源名称:")
            if not ok or not name.strip():
                return

            config_manager = ImportConfigManager()
            success = config_manager.add_data_source(
                DataSourceConfig(name=name.strip(), plugin_name=name.strip())
            )
            if success:
                QMessageBox.information(self, "添加数据源", f"数据源「{name.strip()}」添加成功")
                self._load_data_sources()
            else:
                QMessageBox.warning(self, "添加数据源", "添加数据源失败")
        except Exception as e:
            logger.error(f"添加数据源失败: {e}")
            show_user_error(self, "添加数据源", e, context='添加数据源失败:', level='warning')
    
    def _edit_data_source(self):
        """编辑数据源（切换启用状态）"""
        try:
            selected = self.sources_table.selectedItems()
            if not selected:
                QMessageBox.warning(self, "编辑数据源", "请先选择要编辑的数据源")
                return
            row = selected[0].row()
            name = self.sources_table.item(row, 0).text()

            from core.importdata.import_config_manager import ImportConfigManager
            config_manager = ImportConfigManager()
            source = config_manager.get_data_source(name)
            if not source:
                QMessageBox.warning(self, "编辑数据源", f"数据源「{name}」不存在")
                return

            new_enabled = not source.enabled
            success = config_manager.update_data_source(name, enabled=new_enabled)
            if success:
                new_state = "启用" if new_enabled else "禁用"
                QMessageBox.information(self, "编辑数据源", f"数据源「{name}」已{new_state}")
                self._load_data_sources()
            else:
                QMessageBox.warning(self, "编辑数据源", "编辑数据源失败")
        except Exception as e:
            logger.error(f"编辑数据源失败: {e}")
            show_user_error(self, "编辑数据源", e, context='编辑数据源失败:', level='warning')
    
    def _delete_data_source(self):
        """删除数据源"""
        try:
            selected = self.sources_table.selectedItems()
            if not selected:
                QMessageBox.warning(self, "删除数据源", "请先选择要删除的数据源")
                return
            row = selected[0].row()
            name = self.sources_table.item(row, 0).text()

            reply = QMessageBox.question(
                self, "删除数据源", f"确定要删除数据源「{name}」吗？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No
            )
            if reply != QMessageBox.Yes:
                return

            from core.importdata.import_config_manager import ImportConfigManager
            config_manager = ImportConfigManager()
            success = config_manager.remove_data_source(name)
            if success:
                QMessageBox.information(self, "删除数据源", f"数据源「{name}」已删除")
                self._load_data_sources()
            else:
                QMessageBox.warning(self, "删除数据源", "删除数据源失败")
        except Exception as e:
            logger.error(f"删除数据源失败: {e}")
            show_user_error(self, "删除数据源", e, context='删除数据源失败:', level='warning')
    
    def _test_data_source(self):
        """测试数据源连接"""
        try:
            from core.services.unified_data_manager import UnifiedDataManager
            data_manager = UnifiedDataManager()
            success = data_manager.test_connection()
            if success:
                QMessageBox.information(self, "测试数据源连接", "数据源连接正常")
            else:
                QMessageBox.warning(self, "测试数据源连接", "数据源连接失败，请检查数据源配置")
        except Exception as e:
            logger.error(f"测试数据源连接失败: {e}")
            show_user_error(self, "测试数据源连接", e, context='测试数据源连接失败:', level='warning')
    
    def _check_data_quality(self):
        try:
            # R278 数据治理：改走 DI 单例 + 真实数据样本评估。
            # 原实现直接 new 且无参调用 assess_quality() → DataQualityMonitor 对
            # None 返回固定 0.7 分 / 默认 90 分占位，质量面板数字失真。
            from core.containers import get_service_container
            from core.data_quality_risk_manager import DataQualityRiskManager
            quality_manager = get_service_container().resolve(DataQualityRiskManager)

            sample_df = self._get_quality_sample_data()
            if sample_df is None or sample_df.empty:
                self.quality_progress.setValue(0); self.quality_progress.setFormat("数据质量: 未评估")
                QMessageBox.information(self, "质量检查", "数据库中暂无K线数据可评估，请先导入/获取数据后再检查")
                return

            report = quality_manager.assess_quality(
                sample_df, 'kline',
                {'source': 'data_management_dialog', 'sample_rows': len(sample_df)}
            )
            score = report.get('quality_score')
            if isinstance(score,bool) or not isinstance(score,(int,float)) or score!=score or abs(score)==float('inf') or not (0<=score<=100):
                score=None  # 越界/NaN质量分未评估,不钳制冒充
            if score is None:
                self.quality_progress.setValue(0); self.quality_progress.setFormat("数据质量: 未评估")
            else:
                self.quality_progress.setFormat("数据质量评分: %p%"); self.quality_progress.setValue(int(score))
            self.quality_progress.setStyleSheet(self.quality_progress.styleSheet().replace(
                '#28a745',
                '#28a745' if (score is not None and score >= 80) else ('#ffc107' if (score is not None and score >= 60) else '#dc3545')
            ))

            self.quality_table.setRowCount(0)
            _dim_issues=report.get('dimension_issues') if isinstance(report.get('dimension_issues'),dict) else {}
            def _iss(_k):
                _v=_dim_issues.get(_k, report.get(f'{_k}_issues'))
                return _v if isinstance(_v,int) and not isinstance(_v,bool) and _v>=0 else '未评估'
            checks = [
                ("完整性", report.get('completeness'), _iss('completeness'), "数据字段是否完整"),
                ("准确性", report.get('accuracy'), _iss('accuracy'), "数据值是否在合理范围"),
                ("时效性", report.get('timeliness'), _iss('timeliness'), "数据是否及时更新"),
                ("一致性", report.get('consistency'), _iss('consistency'), "多数据源数据是否一致"),
                ("唯一性", report.get('uniqueness'), _iss('uniqueness'), "是否存在重复数据"),
            ]

            for check_name, check_score, issues, detail in checks:
                if isinstance(check_score,bool) or not isinstance(check_score,(int,float)) or check_score!=check_score or abs(check_score)==float('inf') or not (0<=check_score<=100):
                    check_score=None
                row = self.quality_table.rowCount()
                self.quality_table.insertRow(row)
                self.quality_table.setItem(row, 0, QTableWidgetItem(check_name))
                status_item = QTableWidgetItem("未评估" if check_score is None else ("通过" if check_score >= 80 else ("警告" if check_score >= 60 else "异常")))
                self.quality_table.setItem(row, 1, status_item)
                self.quality_table.setItem(row, 2, QTableWidgetItem(str(issues)))
                self.quality_table.setItem(row, 3, QTableWidgetItem(detail))

            QMessageBox.information(
                self, "质量检查",
                f"数据质量检查完成，综合评分: {score:.0f}分（样本: {len(sample_df)} 条K线）" if score is not None else f"数据质量未评估（样本: {len(sample_df)} 条K线）")
        except Exception as e:
            logger.warning(f"数据质量检查失败: {e}")
            self.quality_progress.setValue(0); self.quality_progress.setFormat("数据质量: 检查失败未评估")
            show_user_error(self, "质量检查", e, context='数据质量检查失败:', level='warning')

    def _get_quality_sample_data(self):
        """R278：从数据库读取数据量最大的 symbol 的最近 K 线样本用于真实质量评估"""
        try:
            from core.asset_database_manager import get_asset_separated_database_manager
            from core.plugin_types import AssetType
            asset_manager = get_asset_separated_database_manager()
            with asset_manager.get_connection(AssetType.STOCK_A) as conn:
                sample = conn.execute(
                    """
                    SELECT * FROM historical_kline_data
                    WHERE symbol = (
                        SELECT symbol FROM historical_kline_data
                        GROUP BY symbol ORDER BY COUNT(*) DESC LIMIT 1
                    )
                    ORDER BY timestamp DESC LIMIT 1000
                    """
                ).df()
                return sample
        except Exception as e:
            logger.debug(f"读取质量样本失败: {e}")
            return None

    def _fix_data_issues(self):
        """修复数据问题（当前为诊断模式，基于真实数据输出质量报告与建议）"""
        try:
            # R278 数据治理：改走 DI 单例 + 真实数据样本评估（原实现无参 assess_quality 占位失真）
            from core.containers import get_service_container
            from core.data_quality_risk_manager import DataQualityRiskManager
            quality_manager = get_service_container().resolve(DataQualityRiskManager)

            sample_df = self._get_quality_sample_data()
            if sample_df is None or sample_df.empty:
                QMessageBox.information(self, "数据问题诊断", "数据库中暂无K线数据可评估，请先导入/获取数据")
                return

            report = quality_manager.assess_quality(
                sample_df, 'kline',
                {'source': 'data_management_dialog', 'sample_rows': len(sample_df)}
            )
            score = report.get('quality_score')
            issues = report.get('issues', 0)
            recommendations = report.get('recommendations', [])

            lines = [
                f"数据质量综合评分: {score if score is not None else '未评估'} 分（样本: {len(sample_df)} 条K线）",
                f"待处理问题数量: {issues} 个",
            ]
            if recommendations:
                lines.append("")
                lines.append("建议措施:")
                for idx, rec in enumerate(recommendations, 1):
                    lines.append(f"{idx}. {rec}")
            else:
                lines.append("")
                lines.append("暂无待处理建议")

            QMessageBox.information(self, "数据问题诊断", "\n".join(lines))
        except Exception as e:
            logger.error(f"数据问题诊断失败: {e}")
            show_user_error(self, "数据问题诊断", e, context='数据问题诊断失败:', level='warning')
    
    def load_statistics(self):
        try:
            from core.importdata.import_config_manager import ImportConfigManager
            config_manager = ImportConfigManager()
            stats = config_manager.get_statistics()

            tasks = stats.get('tasks', {})
            history = stats.get('history_30_days', {})
            sources = stats.get('data_sources', {})

            total_runs = _strict_count(history.get('total_runs'))
            successful = _strict_count(history.get('successful_runs'))
            failed = _strict_count(history.get('failed_runs'))
            total_imported = _strict_count(history.get('total_imported'))
            db_count = _strict_count(sources.get('total'))
            _stats_degraded = (None in (total_runs, successful, failed)
                               or (total_runs is not None and successful is not None
                                   and failed is not None and successful + failed > total_runs))

            if hasattr(self, 'overview_widget'):
                layout = self.overview_widget.layout()
                for i in range(layout.count()):
                    item = layout.itemAt(i)
                    if isinstance(item, QGridLayout) or hasattr(item, 'itemAt'):
                        grid = item if isinstance(item, QGridLayout) else item.layout()
                        if grid:
                            for j in range(grid.count()):
                                grid_item = grid.itemAt(j)
                                if grid_item and grid_item.widget():
                                    widget = grid_item.widget()
                                    if hasattr(widget, 'value_label'):
                                        value_label = widget.value_label
                                        parent_text = widget.findChild(QLabel, '', Qt.FindDirectChildrenOnly)
                                        if parent_text is None:
                                            continue
                                        text = value_label.text()
                                        if j == 0:
                                            value_label.setText(_count_display(total_runs))
                                        elif j == 1:
                                            value_label.setText(_count_display(successful))
                                        elif j == 2:
                                            value_label.setText(_count_display(failed))
                                        elif j == 3:
                                            value_label.setText("--")
                                        elif j == 4:
                                            value_label.setText(_count_display(db_count))
                                        elif j == 5:
                                            value_label.setText("--")  # 质量未评估不以进度条0冒充评分

            self.recent_list.clear()
            if _stats_degraded:
                self.recent_list.addItem("⚠️ 统计数据缺失/互核失败(degraded)，缺失项显示 --")
            if total_runs:
                self.recent_list.addItem(f"📊 近30天总执行次数: {total_runs}")
                self.recent_list.addItem(f"✅ 成功导入: {_count_display(successful)} 次")
                if failed:
                    self.recent_list.addItem(f"❌ 失败: {failed} 次")
                if successful is not None:
                    self.recent_list.addItem(f"📈 成功率: {successful / total_runs * 100:.1f}%")
                self.recent_list.addItem(f"📥 总导入记录: {_count_display(total_imported)}")
            elif total_runs == 0:
                self.recent_list.addItem("暂无历史活动记录")
            else:
                self.recent_list.addItem("统计数据不可用")
        except Exception as e:
            logger.warning(f"加载统计数据失败: {e}")
            self.recent_list.clear()
            self.recent_list.addItem("统计数据加载失败，请检查系统配置")
    
    def setup_connections(self):
        self.data_imported.connect(self._on_data_imported)
        self.data_exported.connect(self._on_data_exported)
        self.database_updated.connect(self._on_database_updated)

    def closeEvent(self, event):
        """关闭事件处理（R248 修复：先停止导入/导出线程，避免 QThread GC 崩溃）"""
        try:
            # 停止数据导入/导出线程
            for name, attr in (("数据导入", 'import_thread'), ("数据导出", 'export_thread')):
                thread = getattr(self, attr, None)
                if thread is not None:
                    try:
                        if thread.isRunning():
                            thread.requestInterruption()
                            if not thread.wait(3000):
                                logger.warning(f"{name}线程 3 秒内未退出，继续等待...")
                                if not thread.wait(5000):
                                    logger.warning(f"{name}线程仍未退出，强制终止")
                                    thread.terminate()
                                    thread.wait(1000)
                    except Exception as e:
                        logger.warning(f"停止{name}线程异常: {e}")
        except Exception as e:
            logger.warning(f"关闭对话框停止线程异常: {e}")
        super().closeEvent(event)


def main():
    """主函数"""
    app = QApplication(sys.argv)
    app.setStyle('Fusion')
    
    dialog = UnifiedDataManagementDialog()
    dialog.show()
    
    sys.exit(app.exec_())


if __name__ == '__main__':
    main()
