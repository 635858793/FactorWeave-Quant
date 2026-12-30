from loguru import logger
"""
Tool bar for the trading system

This module contains the tool bar implementation for the trading system.
"""

from PyQt5.QtWidgets import (
    QToolBar, QAction, QToolButton, QMenu,
    QFileDialog, QMessageBox, QDialog, QVBoxLayout,
    QLabel, QPushButton, QLineEdit, QSpinBox, QComboBox,
    QHBoxLayout, QGroupBox, QFormLayout, QDialogButtonBox, QSizePolicy, QWidget
)
from PyQt5.QtCore import Qt, QSize
from PyQt5.QtGui import QIcon, QKeySequence
import os
import traceback
from gui.widgets.log_widget import LogWidget
from core.utils.user_error import show_user_error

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
            logger.warning(f"导入主题管理器失败：{e}")
# log_structured 已替换为直接的 logger 调用

class MainToolBar(QToolBar):
    """主工具栏"""

    def __init__(self, parent=None):
        """初始化工具栏

        Args:
            parent: 父窗口
        """
        try:
            super().__init__(parent)

            self.build_failures = []
            # 初始化缩放级别
            self._zoom_level = 1.0
            self._zoom_history = []
            self._max_zoom_history = 10

            # 初始化日志管理器
            if True:  # 使用 Loguru 日志
                # log_manager 已迁移到 Loguru
                pass
            else:
                # 纯 Loguru 架构，移除 log_manager 依赖
                pass

            # 延迟导入并初始化主题管理器
            _import_theme_manager()
            self.theme_manager = None
            if THEME_MANAGER_AVAILABLE:
                try:
                    self.theme_manager = get_theme_manager()
                except Exception as e:
                    logger.warning(f"获取 ThemeManager 失败：{e}")

            # 初始化 UI
            self.init_ui()

            if self.build_failures:
                logger.warning(f"toolbar_init 部分失败: {self.build_failures}")
            else:
                logger.info("toolbar_init", status="success")

        except Exception as e:
            logger.info(f"初始化工具栏失败：{str(e)}")
            if True:  # 使用 Loguru 日志
                logger.error(f"初始化工具栏失败：{str(e)}")
                logger.error(traceback.format_exc())

    def init_ui(self):
        """Initialize the UI"""
        try:
            # 设置工具栏属性
            self.setMovable(False)
            self.setIconSize(QSize(24, 24))
            self.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)

            # 创建工具栏按钮
            self.create_actions()

        except Exception as e:
            if not hasattr(self, 'build_failures'):
                self.build_failures = []
            self.build_failures.append(f"工具栏: {e}")
            logger.error(f"初始化工具栏失败：{str(e)}")
            try:
                _act = QAction("⚠ 工具栏加载失败", self)
                _act.setEnabled(False)
                _act.setStatusTip(str(e))
                self.addAction(_act)
            except Exception:
                pass

    def create_actions(self):
        """创建工具栏按钮"""
        # 文件操作: 应用无文档模型, 未实现。禁用不冒充可用（与 menu_bar 一致）
        for attr, icon, label in (("new_action", "icons/new.png", "新建"),
                                  ("open_action", "icons/open.png", "打开"),
                                  ("save_action", "icons/save.png", "保存")):
            action = QAction(QIcon(icon), label, self)
            action.setEnabled(False)
            action.setStatusTip("未实现：本应用无文档模型（策略经策略管理维护）")
            action.setToolTip("未实现：本应用无文档模型")
            setattr(self, attr, action)
            self.addAction(action)

        self.addSeparator()

        # 分析工具
        self.analyze_action = QAction(QIcon("icons/analyze.png"), "分析", self)
        self.analyze_action.setStatusTip("分析当前股票")
        self.analyze_action.setShortcut("F5")
        self.analyze_action.triggered.connect(self.analyze_stock)
        self.addAction(self.analyze_action)

        self.backtest_action = QAction(QIcon("icons/backtest.png"), "回测", self)
        self.backtest_action.setStatusTip("回测当前策略")
        self.backtest_action.setShortcut("F6")
        self.backtest_action.triggered.connect(self.run_backtest)
        self.addAction(self.backtest_action)

        self.optimize_action = QAction(QIcon("icons/optimize.png"), "优化", self)
        self.optimize_action.setStatusTip("优化策略参数")
        self.optimize_action.setShortcut("F7")
        self.optimize_action.triggered.connect(self.optimize_strategy)
        self.addAction(self.optimize_action)

        self.addSeparator()

        # 缩放工具
        self.zoom_in_action = QAction(QIcon("icons/zoom_in.png"), "放大", self)
        self.zoom_in_action.setStatusTip("放大图表")
        self.zoom_in_action.setShortcut(QKeySequence("Ctrl+="))
        self.zoom_in_action.triggered.connect(self.zoom_in)
        self.addAction(self.zoom_in_action)

        self.zoom_out_action = QAction(QIcon("icons/zoom_out.png"), "缩小", self)
        self.zoom_out_action.setStatusTip("缩小图表")
        # shortcut owned by menu_bar (Ctrl+-); duplicate = Qt ambiguity, neither fires
        self.zoom_out_action.triggered.connect(self.zoom_out)
        self.addAction(self.zoom_out_action)

        self.reset_zoom_action = QAction(
            QIcon("icons/reset_zoom.png"), "重置缩放", self)
        self.reset_zoom_action.setStatusTip("重置图表缩放")
        # shortcut owned by menu_bar (Ctrl+0); duplicate = Qt ambiguity, neither fires
        self.reset_zoom_action.triggered.connect(self.reset_zoom)
        self.addAction(self.reset_zoom_action)

        self.undo_zoom_action = QAction(QIcon("icons/undo.png"), "撤销缩放", self)
        self.undo_zoom_action.setStatusTip("撤销上一次缩放操作")
        # shortcut owned by menu_bar (Ctrl+Z); duplicate = Qt ambiguity, neither fires
        self.undo_zoom_action.triggered.connect(self.undo_zoom)
        self.addAction(self.undo_zoom_action)

        self.addSeparator()

        # 常用工具
        self.calculator_action = QAction(
            QIcon("icons/calculator.png"), "计算器", self)
        self.calculator_action.setStatusTip("打开计算器")
        # Ctrl+K reserved for command palette (ambiguity kills both)
        self.calculator_action.triggered.connect(self.show_calculator)
        self.addAction(self.calculator_action)

        self.converter_action = QAction(
            QIcon("icons/converter.png"), "单位转换", self)
        self.converter_action.setStatusTip("打开单位转换器")
        self.converter_action.setShortcut("Ctrl+U")
        self.converter_action.triggered.connect(self.show_converter)
        self.addAction(self.converter_action)

        self.settings_action = QAction(QIcon("icons/settings.png"), "设置", self)
        self.settings_action.setStatusTip("打开设置对话框")
        # shortcut owned by menu_bar (Ctrl+,); duplicate = Qt ambiguity, neither fires
        self.settings_action.triggered.connect(self.show_settings)
        self.addAction(self.settings_action)

        # 策略参数优化（快捷入口）
        self.parameter_optimizer_action = QAction(
            QIcon("icons/optimize.png"), "⚡ 参数优化", self)
        self.parameter_optimizer_action.setStatusTip("打开策略参数优化器（支持参数扫描、预设管理和智能推荐）")
        # shortcut owned by menu_bar (Ctrl+Shift+O); duplicate = Qt ambiguity, neither fires
        self.parameter_optimizer_action.triggered.connect(self.show_parameter_optimizer)
        self.addAction(self.parameter_optimizer_action)

        # 搜索框
        self.addSeparator()
        self.search_box = QLineEdit()
        self.search_box.setPlaceholderText("搜索股票代码或名称...")
        self.search_box.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.search_box.returnPressed.connect(self.search_stock)
        self.addWidget(self.search_box)

    def log_message(self, message: str, level: str = "info") -> None:
        """记录日志消息，统一调用主窗口或日志管理器"""
        try:
            parent = self.parentWidget()
            if parent and hasattr(parent, 'log_message'):
                parent.log_message(message, level)
            elif True:  # 使用 Loguru 日志
                level = level.upper()
                if level == "ERROR":
                    logger.error(message)
                elif level == "WARNING":
                    logger.warning(message)
                elif level == "DEBUG":
                    logger.debug(message)
                else:
                    logger.info(message)
            else:
                logger.info(f"[LOG][{level}] {message}")
        except Exception as e:
            logger.info(f"记录日志失败：{str(e)}")
            if True:  # 使用 Loguru 日志
                logger.error(f"记录日志失败：{str(e)}")
                logger.error(traceback.format_exc())

    def new_file(self):
        """Create a new file"""
        try:
            # Create a new empty file
            file_path, _ = QFileDialog.getSaveFileName(
                self,
                "新建文件",
                "",
                "All Files (*);;Python Files (*.py);;Text Files (*.txt)"
            )

            if file_path:
                with open(file_path, 'w', encoding='utf-8') as f:
                    f.write("")
                msg_box = QMessageBox.information(self, "成功", "文件创建成功")

        except Exception as e:
            show_user_error(self, "错误", e, context='创建文件失败：', level='critical')

    def open_file(self):
        """Open a file"""
        try:
            file_path, _ = QFileDialog.getOpenFileName(
                self,
                "打开文件",
                "",
                "All Files (*);;Python Files (*.py);;Text Files (*.txt)"
            )

            if file_path:
                with open(file_path, 'r', encoding='utf-8') as f:
                    content = f.read()
                # R6: content is not loaded into any editor yet; say so.
                msg_box = QMessageBox.information(
                    self, "提示",
                    f"已校验文件可读（{len(content)} 字符），内容打开/编辑功能未接入。")

        except Exception as e:
            show_user_error(self, "错误", e, context='打开文件失败：', level='critical')

    def save_file(self):
        """Save current chart/strategy data to file"""
        try:
            file_path, _ = QFileDialog.getSaveFileName(
                self,
                "保存文件",
                "",
                "JSON Files (*.json);;CSV Files (*.csv);;All Files (*)"
            )

            if not file_path:
                return

            content = self._get_current_content()

            if content is None:
                QMessageBox.warning(self, "警告", "当前没有可保存的数据")
                return

            try:
                if file_path.endswith('.json'):
                    import json
                    with open(file_path, 'w', encoding='utf-8') as f:
                        json.dump(content, f, ensure_ascii=False, indent=2)
                elif file_path.endswith('.csv'):
                    self._save_csv_content(file_path, content)
                else:
                    import json
                    with open(file_path, 'w', encoding='utf-8') as f:
                        json.dump(content, f, ensure_ascii=False, indent=2)

                QMessageBox.information(self, "成功", f"文件已保存到：{file_path}")
                logger.info(f"文件保存成功: {file_path}")

            except Exception as write_error:
                QMessageBox.critical(self, "错误", f"写入文件失败：{str(write_error)}")
                logger.error(f"文件写入失败: {write_error}")

        except Exception as e:
            show_user_error(self, "错误", e, context='保存文件失败：', level='critical')
            logger.error(f"保存文件操作失败: {e}")

    def _get_current_content(self):
        """Get current chart/strategy data from parent window

        Returns:
            dict: Current data or None if no data available
        """
        try:
            parent = self.parentWidget()
            if parent is None:
                logger.debug("ToolBar没有父窗口，尝试其他方式获取数据")
                return self._get_fallback_content()

            if hasattr(parent, '_current_asset_data') and parent._current_asset_data:
                data = parent._current_asset_data.copy()
                if hasattr(parent, '_current_symbol'):
                    data['symbol'] = parent._current_symbol
                if hasattr(parent, '_current_market'):
                    data['market'] = parent._current_market
                logger.debug(f"从主窗口获取资产数据: {data.get('symbol', 'unknown')}")
                return data

            if hasattr(parent, '_panels'):
                for panel_name, panel in parent._panels.items():
                    if hasattr(panel, 'get_export_data'):
                        try:
                            data = panel.get_export_data()
                            if data:
                                logger.debug(f"从面板获取导出数据: {panel_name}")
                                return data
                        except Exception as e:
                            logger.debug(f"从面板获取导出数据失败: {e}")

            if hasattr(parent, 'current_kdata'):
                try:
                    kdata = parent.current_kdata
                    if kdata is not None and len(kdata) > 0:
                        data = {
                            'type': 'kdata',
                            'symbol': getattr(parent, '_current_symbol', 'unknown'),
                            'data': kdata.to_dict('records') if hasattr(kdata, 'to_dict') else list(kdata)
                        }
                        logger.debug("从主窗口获取K线数据")
                        return data
                except Exception as e:
                    logger.debug(f"从主窗口获取K线数据失败: {e}")

            if hasattr(parent, 'get_export_data'):
                try:
                    data = parent.get_export_data()
                    if data:
                        logger.debug("从主窗口直接获取导出数据")
                        return data
                except Exception as e:
                    logger.debug(f"从主窗口直接获取导出数据失败: {e}")

            logger.debug("未找到可导出的数据，使用默认内容")
            return self._get_fallback_content()

        except Exception as e:
            logger.warning(f"获取当前内容失败: {e}")
            return self._get_fallback_content()

    def _get_fallback_content(self):
        """无真实数据时返回 None, 由 save_file 明示警告。

        此前返回占位 dict 冒充保存成功, 且引用未导入的 pd/datetime
        直接 NameError 使保存崩溃。"""
        return None

    def _save_csv_content(self, file_path: str, content: dict):
        """Save content as CSV file

        Args:
            file_path: Target file path
            content: Data dictionary to save
        """
        import csv

        with open(file_path, 'w', encoding='utf-8', newline='') as f:
            if content.get('type') == 'kdata' and 'data' in content:
                if content['data']:
                    writer = csv.DictWriter(f, fieldnames=content['data'][0].keys())
                    writer.writeheader()
                    writer.writerows(content['data'])
            else:
                writer = csv.writer(f)
                writer.writerow(['key', 'value'])
                for key, value in content.items():
                    if key not in ('data',):
                        writer.writerow([key, value])

    def show_settings(self):
        """Show settings dialog"""
        try:
            parent = self.parentWidget()
            if parent is not None and hasattr(parent, 'show_settings'):
                parent.show_settings()
                return
            # 父窗口未注入时直接打开真设置对话框, 不再静默无反应
            from gui.dialogs.settings_dialog import SettingsDialog
            SettingsDialog(parent=parent or self).exec_()
        except Exception as e:
            logger.error(f"显示设置对话框失败：{str(e)}")
            show_user_error(self, "错误", e, context='打开设置失败：', level='critical')

    def analyze_stock(self):
        """分析当前股票（委托父窗口处理）"""
        try:
            parent = self.parentWidget()
            if parent and hasattr(parent, 'analyze_current_stock'):
                parent.analyze_current_stock()
            elif parent and hasattr(parent, 'show_analysis'):
                parent.show_analysis()
            else:
                logger.info("分析功能：父窗口不支持分析操作")
                QMessageBox.information(self, "提示", "请先在主窗口中选择股票数据后再进行分析")
        except Exception as e:
            logger.error(f"执行分析操作失败：{str(e)}")

    def run_backtest(self):
        """回测当前策略（委托父窗口处理）"""
        try:
            parent = self.parentWidget()
            if parent and hasattr(parent, 'run_backtest'):
                parent.run_backtest()
            elif parent and hasattr(parent, 'show_backtest'):
                parent.show_backtest()
            else:
                logger.info("回测功能：父窗口不支持回测操作")
                QMessageBox.information(self, "提示", "请先打开策略并加载数据后再进行回测")
        except Exception as e:
            logger.error(f"执行回测操作失败：{str(e)}")

    def optimize_strategy(self):
        """优化当前策略参数（委托父窗口处理）"""
        try:
            parent = self.parentWidget()
            if parent and hasattr(parent, 'optimize_strategy'):
                parent.optimize_strategy()
            elif parent and hasattr(parent, 'show_optimization'):
                parent.show_optimization()
            else:
                logger.info("优化功能：父窗口不支持优化操作，打开参数优化器")
                self.show_parameter_optimizer()
        except Exception as e:
            logger.error(f"执行优化操作失败：{str(e)}")

    def search_stock(self):
        """搜索股票代码或名称（委托父窗口处理）"""
        try:
            query = self.search_box.text().strip()
            if not query:
                return
            parent = self.parentWidget()
            if parent and hasattr(parent, 'search_stock'):
                parent.search_stock(query)
            elif parent and hasattr(parent, 'on_search'):
                parent.on_search(query)
            else:
                logger.info(f"搜索 '{query}'：父窗口不支持搜索操作")
                QMessageBox.information(self, "提示", "搜索暂不可用：主窗口未接入搜索处理")
        except Exception as e:
            logger.error(f"搜索股票失败：{str(e)}")

    def show_calculator(self):
        """打开计算器 (委托真对话框; 此前内联版按钮未接任何信号, 点了没反应)"""
        try:
            from gui.dialogs.calculator_dialog import CalculatorDialog
            CalculatorDialog(parent=self.parentWidget() or self).exec_()
        except Exception as e:
            logger.error(f"显示计算器失败：{str(e)}")
            show_user_error(self, "错误", e, context='打开计算器失败：', level='critical')

    def show_converter(self):
        """打开单位转换器 (委托真对话框; 此前内联版按钮未接任何信号, 点了没反应)"""
        try:
            from gui.dialogs.converter_dialog import ConverterDialog
            ConverterDialog(parent=self.parentWidget() or self).exec_()
        except Exception as e:
            logger.error(f"显示单位转换器失败：{str(e)}")
            show_user_error(self, "错误", e, context='打开单位转换器失败：', level='critical')

    def resizeEvent(self, event):
        """窗口大小改变事件处理"""
        super().resizeEvent(event)
        self._update_responsive_layout()

    def _update_responsive_layout(self):
        """更新响应式布局"""
        try:
            window_width = self.width()

            logger.debug(f"MainToolBar 响应式布局更新：{window_width}")

            # 更新搜索框宽度
            if hasattr(self, 'search_box'):
                search_width = max(150, int(window_width * 0.15))
                self.search_box.setMinimumWidth(search_width)
                self.search_box.setMaximumWidth(int(window_width * 0.25))

        except Exception as e:
            logger.error(f"更新响应式布局失败：{e}")

    def zoom_in(self):
        """放大图表"""
        try:
            logger.info(f"执行放大操作，当前缩放级别：{self._zoom_level}")
            
            # 保存当前缩放级别到历史记录
            self._zoom_history.append(self._zoom_level)
            if len(self._zoom_history) > self._max_zoom_history:
                self._zoom_history.pop(0)
            
            # 增加缩放级别
            self._zoom_level = min(self._zoom_level + 0.1, 3.0)
            logger.info(f"放大后缩放级别：{self._zoom_level}")
            
            # 通知父窗口更新缩放
            self._notify_zoom_change()
            
        except Exception as e:
            logger.error(f"放大操作失败：{e}")

    def zoom_out(self):
        """缩小图表"""
        try:
            logger.info(f"执行缩小操作，当前缩放级别：{self._zoom_level}")
            
            # 保存当前缩放级别到历史记录
            self._zoom_history.append(self._zoom_level)
            if len(self._zoom_history) > self._max_zoom_history:
                self._zoom_history.pop(0)
            
            # 减小缩放级别
            self._zoom_level = max(self._zoom_level - 0.1, 0.5)
            logger.info(f"缩小后缩放级别：{self._zoom_level}")
            
            # 通知父窗口更新缩放
            self._notify_zoom_change()
            
        except Exception as e:
            logger.error(f"缩小操作失败：{e}")

    def reset_zoom(self):
        """重置缩放"""
        try:
            logger.info(f"执行重置缩放操作，当前缩放级别：{self._zoom_level}")
            
            # 保存当前缩放级别到历史记录
            self._zoom_history.append(self._zoom_level)
            if len(self._zoom_history) > self._max_zoom_history:
                self._zoom_history.pop(0)
            
            # 重置缩放级别
            self._zoom_level = 1.0
            logger.info(f"重置后缩放级别：{self._zoom_level}")
            
            # 通知父窗口更新缩放
            self._notify_zoom_change()
            
        except Exception as e:
            logger.error(f"重置缩放操作失败：{e}")

    def undo_zoom(self):
        """撤销缩放"""
        try:
            if not self._zoom_history:
                logger.info("没有可撤销的缩放操作")
                return
            
            # 从历史记录中恢复上一个缩放级别
            self._zoom_level = self._zoom_history.pop()
            logger.info(f"撤销缩放操作，恢复缩放级别：{self._zoom_level}")
            
            # 通知父窗口更新缩放
            self._notify_zoom_change()
            
        except Exception as e:
            logger.error(f"撤销缩放操作失败：{e}")

    def _notify_zoom_change(self):
        """通知父窗口缩放级别改变"""
        try:
            parent = self.parentWidget()
            if parent and hasattr(parent, 'on_zoom_changed'):
                parent.on_zoom_changed(self._zoom_level)
            else:
                logger.debug("父窗口不支持缩放通知")
        except Exception as e:
            logger.error(f"通知缩放改变失败：{e}")

    def show_parameter_optimizer(self):
        """显示参数优化器"""
        try:
            from gui.widgets.parameter_editor import ParameterEditorWidget
            from core.strategy.strategy_engine import get_strategy_engine
            from core.trading.trading_mode import ModeContext

            # 创建独立对话框
            dialog = QDialog(self)
            dialog.setWindowTitle("⚡ 策略参数优化")
            dialog.resize(800, 900)
            dialog.setMinimumSize(700, 600)

            # 主布局
            main_layout = QVBoxLayout(dialog)

            # 策略选择区域
            strategy_selection_widget = QWidget()
            strategy_selection_layout = QHBoxLayout(strategy_selection_widget)
            strategy_selection_layout.setContentsMargins(10, 10, 10, 10)

            strategy_label = QLabel("选择策略:")
            strategy_label.setStyleSheet("font-weight: bold; font-size: 12px;")
            strategy_selection_layout.addWidget(strategy_label)

            strategy_combo = QComboBox()
            strategy_combo.setMinimumWidth(300)
            strategy_selection_layout.addWidget(strategy_combo)
            strategy_selection_layout.addStretch()

            # 加载策略列表
            try:
                strategy_engine = get_strategy_engine()
                strategies = strategy_engine.get_available_strategies()
                for strategy in strategies:
                    strategy_combo.addItem(strategy['name'], strategy['id'])
            except Exception as e:
                logger.warning(f"加载策略列表失败，使用默认列表：{e}")
                # 添加默认策略
                default_strategies = ["MA 策略", "MACD 策略", "RSI 策略", "KDJ 策略", "布林带策略"]
                for i, name in enumerate(default_strategies):
                    strategy_combo.addItem(name, f"strategy_{i}")

            main_layout.addWidget(strategy_selection_widget)

            # 创建参数编辑器
            parameter_editor = ParameterEditorWidget(parent=dialog)
            main_layout.addWidget(parameter_editor)

            # 策略选择变化时加载参数
            def load_strategy_parameters():
                strategy_name = strategy_combo.currentText()
                strategy_id = strategy_combo.currentData()

                try:
                    strategy_engine = get_strategy_engine()
                    strategy = strategy_engine.get_strategy_instance(strategy_name)

                    # 创建 mode_context
                    mode_context = ModeContext.create_backtest()
                    strategy.set_mode_context(mode_context)

                    # 更新参数编辑器
                    parameter_editor.strategy = strategy
                    parameter_editor.mode_context = mode_context

                    # 重新加载参数 UI
                    parameter_editor._load_strategy_parameters()

                    logger.info(f"已加载策略参数：{strategy_name}")

                except Exception as e:
                    logger.error(f"加载策略参数失败：{e}")

            # 连接信号
            strategy_combo.currentIndexChanged.connect(load_strategy_parameters)

            # 初始加载
            if strategy_combo.count() > 0:
                load_strategy_parameters()

            # 添加底部按钮
            button_layout = QHBoxLayout()
            button_layout.addStretch()

            close_btn = QPushButton("关闭")
            close_btn.clicked.connect(dialog.close)
            button_layout.addWidget(close_btn)

            main_layout.addLayout(button_layout)

            # 显示对话框
            dialog.exec_()

            logger.info("策略参数优化对话框已关闭")

        except ImportError as e:
            logger.error(f"参数优化组件不可用：{e}")
            show_user_error(self, "错误", e, context='参数优化功能不可用：', level='warning')
        except Exception as e:
            logger.error(f"策略优化失败：{e}")
            show_user_error(self, "错误", e, context='无法打开参数优化：', level='warning')
