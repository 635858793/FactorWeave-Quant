"""
设置对话框

提供应用程序设置界面，包括主题管理、基本设置等功能。
"""

from loguru import logger
from core.utils.user_error import sanitize
import os
from typing import Optional, Dict, Any
from PyQt5.QtWidgets import (
    QVBoxLayout, QHBoxLayout, QTabWidget, QWidget,
    QGroupBox, QFormLayout, QComboBox, QSpinBox, QCheckBox,
    QListWidget, QPushButton, QTextEdit, QLabel, QDialogButtonBox,
    QMessageBox, QFileDialog, QInputDialog, QLineEdit, QDoubleSpinBox
)
from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtGui import QFont

from .base_dialog import BaseDialog
from core.utils.user_error import show_user_error

logger = logger


class SettingsDialog(BaseDialog):
    """设置对话框"""

    # 信号
    theme_changed = pyqtSignal(str)
    settings_applied = pyqtSignal(dict)

    def __init__(self, parent: Optional[QWidget] = None,
                 theme_manager=None, theme_service=None, config_service=None,
                 initial_tab_index=0):
        """
        初始化设置对话框

        Args:
            parent: 父窗口组件
            theme_manager: 主题管理器（新）
            theme_service: 主题服务（已废弃，为兼容性保留）
            config_service: 配置服务
            initial_tab_index: 初始显示的标签页索引
        """
        # 优先使用theme_manager，向后兼容theme_service
        self.theme_service = theme_manager if theme_manager else theme_service
        self.config_service = config_service
        self.initial_tab_index = initial_tab_index

        super().__init__(
            parent,
            title="设置",
            min_size=(800, 600),
            settings_key="SettingsDialog",
            theme_manager=theme_manager
        )

        self._original_theme = None
        self._previewed_theme = None
        self._create_widgets()
        if not self.config_service:
            # 无配置服务：明示并禁用应用/确定，禁止假“已应用”
            for _b in (getattr(self, 'apply_btn', None), getattr(self, 'ok_btn', None)):
                if _b is not None:
                    _b.setEnabled(False)
                    _b.setToolTip("配置服务未接入，设置不可保存")

        self._load_current_settings()
        self._original_theme = self.theme_combo.currentText() or None

        # 连接信号
        self._connect_signals()

        # 跳转到指定标签页
        if self.initial_tab_index >= 0:
            self.tab_widget.setCurrentIndex(self.initial_tab_index)

    def _create_widgets(self) -> None:
        """创建UI组件"""
        # 创建主布局
        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(10, 10, 10, 10)
        main_layout.setSpacing(10)
        if not self.config_service:
            _b = QLabel("⚠ 配置服务未接入：设置不可保存/应用（应用与确定已禁用）。")
            _b.setWordWrap(True); main_layout.addWidget(_b)
        else:
            _b = QLabel("注：字体大小立即应用；语言/自动保存/自动加载/更新间隔仅保存，待对应模块读取后生效。")
            _b.setWordWrap(True); main_layout.addWidget(_b)

        # 创建选项卡
        self.tab_widget = QTabWidget()
        main_layout.addWidget(self.tab_widget)

        # 创建基本设置选项卡
        self._create_basic_settings_tab()

        # 创建主题管理选项卡
        self._create_theme_management_tab()

        # 创建DuckDB配置选项卡
        self._create_duckdb_config_tab()

        # 创建GPU配置选项卡
        self._create_gpu_config_tab()

        # 创建AI预测配置选项卡
        self._create_ai_prediction_config_tab()

        # 创建按钮
        self._create_buttons(main_layout)

    def _create_basic_settings_tab(self) -> None:
        """创建基本设置选项卡"""
        basic_tab = QWidget()
        basic_layout = QVBoxLayout(basic_tab)
        basic_layout.setContentsMargins(10, 10, 10, 10)
        basic_layout.setSpacing(10)

        # 外观设置组
        appearance_group = QGroupBox("外观设置")
        appearance_layout = QFormLayout(appearance_group)

        # 主题选择
        self.theme_combo = QComboBox()
        if self.theme_service:
            themes = self.theme_service.get_available_themes()
            # get_available_themes()返回字典，需要提取键（主题名称）
            theme_names = list(themes.keys()) if isinstance(themes, dict) else themes
            self.theme_combo.addItems(theme_names)
        appearance_layout.addRow("主题:", self.theme_combo)

        # 字体大小
        self.font_size_spin = QSpinBox()
        self.font_size_spin.setRange(8, 24)
        self.font_size_spin.setValue(12)
        self.font_size_spin.setSuffix("pt")
        appearance_layout.addRow("字体大小:", self.font_size_spin)

        basic_layout.addWidget(appearance_group)

        # 行为设置组
        behavior_group = QGroupBox("行为设置")
        behavior_layout = QFormLayout(behavior_group)

        # 语言设置
        self.language_combo = QComboBox()
        self.language_combo.addItems(["简体中文", "English"])
        behavior_layout.addRow("语言:", self.language_combo)

        # 自动保存
        self.auto_save_checkbox = QCheckBox("启用自动保存")
        self.auto_save_checkbox.setChecked(True)
        behavior_layout.addRow("", self.auto_save_checkbox)

        # 启动时自动加载上次项目
        self.auto_load_checkbox = QCheckBox("启动时自动加载上次项目")
        self.auto_load_checkbox.setChecked(False)
        behavior_layout.addRow("", self.auto_load_checkbox)

        basic_layout.addWidget(behavior_group)

        # 数据设置组
        data_group = QGroupBox("数据设置")
        data_layout = QFormLayout(data_group)

        # 数据更新间隔
        self.update_interval_spin = QSpinBox()
        self.update_interval_spin.setRange(1, 60)
        self.update_interval_spin.setValue(5)
        self.update_interval_spin.setSuffix("分钟")
        data_layout.addRow("数据更新间隔:", self.update_interval_spin)

        # 缓存大小限制
        self.cache_size_spin = QSpinBox()
        self.cache_size_spin.setRange(100, 10000)
        self.cache_size_spin.setValue(1000)
        self.cache_size_spin.setSuffix("MB")
        data_layout.addRow("缓存大小限制:", self.cache_size_spin)

        basic_layout.addWidget(data_group)

        basic_layout.addStretch()
        self.tab_widget.addTab(basic_tab, "基本设置")

    def _create_theme_management_tab(self) -> None:
        """创建主题管理选项卡"""
        theme_tab = QWidget()
        theme_layout = QVBoxLayout(theme_tab)
        theme_layout.setContentsMargins(10, 10, 10, 10)
        theme_layout.setSpacing(10)

        # 主题列表
        list_label = QLabel("主题列表:")
        list_label.setFont(QFont("Microsoft YaHei", 10, QFont.Bold))
        theme_layout.addWidget(list_label)

        self.theme_list = QListWidget()
        self.theme_list.setMaximumHeight(150)
        if self.theme_service:
            themes = self.theme_service.get_available_themes()
            # get_available_themes()返回字典，需要提取键（主题名称）
            theme_names = list(themes.keys()) if isinstance(themes, dict) else themes
            self.theme_list.addItems(theme_names)
        theme_layout.addWidget(self.theme_list)

        # 主题操作按钮
        btn_layout = QHBoxLayout()

        self.preview_btn = QPushButton("预览主题")
        self.import_btn = QPushButton("导入主题")
        self.export_btn = QPushButton("导出主题")
        self.delete_btn = QPushButton("删除主题")
        self.rename_btn = QPushButton("重命名主题")

        btn_layout.addWidget(self.preview_btn)
        btn_layout.addWidget(self.import_btn)
        btn_layout.addWidget(self.export_btn)
        btn_layout.addWidget(self.delete_btn)
        btn_layout.addWidget(self.rename_btn)
        btn_layout.addStretch()

        theme_layout.addLayout(btn_layout)

        # 主题内容预览
        preview_label = QLabel("主题内容预览:")
        preview_label.setFont(QFont("Microsoft YaHei", 10, QFont.Bold))
        theme_layout.addWidget(preview_label)

        self.theme_content_edit = QTextEdit()
        self.theme_content_edit.setReadOnly(True)
        self.theme_content_edit.setMaximumHeight(200)
        self.theme_content_edit.setFont(QFont("Consolas", 9))
        theme_layout.addWidget(self.theme_content_edit)

        self.tab_widget.addTab(theme_tab, "主题管理")

    def _create_duckdb_config_tab(self) -> None:
        """创建DuckDB配置选项卡"""
        duckdb_tab = QWidget()
        duckdb_layout = QVBoxLayout(duckdb_tab)
        duckdb_layout.setContentsMargins(10, 10, 10, 10)
        duckdb_layout.setSpacing(10)

        # DuckDB配置说明
        info_group = QGroupBox("DuckDB性能配置")
        info_layout = QVBoxLayout(info_group)

        info_label = QLabel("""
        <p><b>DuckDB</b> 是系统的高性能分析数据库，用于存储和查询回测结果、性能指标等数据。</p>
        <p>通过优化DuckDB配置，可以显著提升数据查询和分析性能。</p>
        <p>配置包括内存限制、线程数、缓存设置等关键参数。</p>
        """)
        info_label.setWordWrap(True)
        info_label.setStyleSheet("QLabel { padding: 10px; border-radius: 5px; }")
        info_layout.addWidget(info_label)

        duckdb_layout.addWidget(info_group)

        # 快速配置组
        quick_group = QGroupBox("快速配置")
        quick_layout = QFormLayout(quick_group)

        # 性能模式选择
        self.performance_mode_combo = QComboBox()
        self.performance_mode_combo.addItems([
            "自动优化 (推荐)",
            "高性能模式",
            "内存节约模式",
            "平衡模式"
        ])
        quick_layout.addRow("性能模式:", self.performance_mode_combo)

        # 内存限制
        self.memory_limit_spin = QSpinBox()
        self.memory_limit_spin.setRange(1, 64)
        self.memory_limit_spin.setValue(8)
        self.memory_limit_spin.setSuffix("GB")
        quick_layout.addRow("内存限制:", self.memory_limit_spin)

        # 线程数
        self.thread_count_spin = QSpinBox()
        self.thread_count_spin.setRange(1, 32)
        self.thread_count_spin.setValue(4)
        quick_layout.addRow("线程数:", self.thread_count_spin)

        duckdb_layout.addWidget(quick_group)

        # 操作按钮组
        button_group = QGroupBox("配置管理")
        button_layout = QVBoxLayout(button_group)

        # 打开高级配置按钮
        self.advanced_config_btn = QPushButton("高级配置管理")

        self.advanced_config_btn.clicked.connect(self._open_advanced_duckdb_config)
        button_layout.addWidget(self.advanced_config_btn)

        # 应用快速配置按钮
        self.apply_quick_config_btn = QPushButton("应用快速配置")

        self.apply_quick_config_btn.clicked.connect(self._apply_quick_duckdb_config)
        button_layout.addWidget(self.apply_quick_config_btn)

        # 重置为默认按钮
        self.reset_duckdb_btn = QPushButton("重置为默认")

        self.reset_duckdb_btn.clicked.connect(self._reset_duckdb_config)
        button_layout.addWidget(self.reset_duckdb_btn)

        duckdb_layout.addWidget(button_group)

        # 状态显示
        self.duckdb_status_label = QLabel("状态: 配置正常")
        self.duckdb_status_label.setStyleSheet("""
            QLabel {
                background-color: #d4edda;
                color: #155724;
                border: 1px solid #c3e6cb;
                padding: 8px;
                border-radius: 5px;
                font-weight: bold;
            }
        """)
        duckdb_layout.addWidget(self.duckdb_status_label)

        duckdb_layout.addStretch()
        self.tab_widget.addTab(duckdb_tab, "DuckDB配置")

    def _open_advanced_duckdb_config(self) -> None:
        """打开高级DuckDB配置对话框"""
        try:
            from gui.dialogs.duckdb_config_dialog import show_duckdb_config_dialog
            show_duckdb_config_dialog(self)
            self._update_duckdb_status()
        except Exception as e:
            logger.error(f"打开DuckDB高级配置失败: {e}")
            show_user_error(self, "错误", e, context='无法打开DuckDB高级配置:', level='warning')

    def _create_gpu_config_tab(self) -> None:
        """创建GPU配置选项卡"""
        gpu_tab = QWidget()
        gpu_layout = QVBoxLayout(gpu_tab)
        gpu_layout.setContentsMargins(10, 10, 10, 10)
        gpu_layout.setSpacing(10)

        # GPU状态显示
        status_group = QGroupBox("GPU状态")
        status_layout = QFormLayout(status_group)

        self.gpu_enabled_label = QLabel("检测中...")
        self.gpu_name_label = QLabel("未知")
        self.gpu_memory_label = QLabel("0 MB")
        self.gpu_driver_label = QLabel("未知")

        status_layout.addRow("GPU状态:", self.gpu_enabled_label)
        status_layout.addRow("GPU型号:", self.gpu_name_label)
        status_layout.addRow("显存大小:", self.gpu_memory_label)
        status_layout.addRow("驱动版本:", self.gpu_driver_label)

        gpu_layout.addWidget(status_group)

        # GPU配置
        config_group = QGroupBox("GPU配置")
        config_layout = QFormLayout(config_group)

        # 运行模式
        self.gpu_mode_combo = QComboBox()
        self.gpu_mode_combo.addItems(["自动", "GPU优先", "CPU优先"])
        config_layout.addRow("运行模式:", self.gpu_mode_combo)

        # 显存分配
        self.memory_fraction_spin = QDoubleSpinBox()
        self.memory_fraction_spin.setRange(0.1, 1.0)
        self.memory_fraction_spin.setSingleStep(0.1)
        self.memory_fraction_spin.setValue(0.8)
        self.memory_fraction_spin.setSuffix(" (0.1-1.0)")
        config_layout.addRow("显存分配:", self.memory_fraction_spin)

        # 线程数
        self.inter_op_threads_spin = QSpinBox()
        self.inter_op_threads_spin.setRange(1, 16)
        self.inter_op_threads_spin.setValue(4)
        config_layout.addRow("操作间线程:", self.inter_op_threads_spin)

        self.intra_op_threads_spin = QSpinBox()
        self.intra_op_threads_spin.setRange(1, 16)
        self.intra_op_threads_spin.setValue(4)
        config_layout.addRow("操作内线程:", self.intra_op_threads_spin)

        # 混合精度
        self.mixed_precision_checkbox = QCheckBox("启用混合精度训练 (FP16)")
        self.mixed_precision_checkbox.setChecked(False)
        config_layout.addRow("", self.mixed_precision_checkbox)

        gpu_layout.addWidget(config_group)

        # 操作按钮
        button_group = QGroupBox("操作")
        button_layout = QVBoxLayout(button_group)

        self.detect_gpu_btn = QPushButton("重新检测GPU")
        self.detect_gpu_btn.clicked.connect(self._detect_gpu)
        button_layout.addWidget(self.detect_gpu_btn)

        self.apply_gpu_config_btn = QPushButton("应用GPU配置")
        self.apply_gpu_config_btn.clicked.connect(self._apply_gpu_config)
        button_layout.addWidget(self.apply_gpu_config_btn)

        self.reset_gpu_config_btn = QPushButton("重置为默认")
        self.reset_gpu_config_btn.clicked.connect(self._reset_gpu_config)
        button_layout.addWidget(self.reset_gpu_config_btn)

        gpu_layout.addWidget(button_group)

        # 状态显示
        self.gpu_status_label = QLabel("状态: 配置正常")
        self.gpu_status_label.setStyleSheet("""
            QLabel {
                background-color: #d4edda;
                color: #155724;
                border: 1px solid #c3e6cb;
                padding: 8px;
                border-radius: 5px;
                font-weight: bold;
            }
        """)
        gpu_layout.addWidget(self.gpu_status_label)

        gpu_layout.addStretch()
        self.tab_widget.addTab(gpu_tab, "GPU配置")

        # 初始化GPU状态
        self._detect_gpu()

    def _create_ai_prediction_config_tab(self) -> None:
        """创建AI预测配置选项卡"""
        ai_tab = QWidget()
        ai_layout = QVBoxLayout(ai_tab)
        ai_layout.setContentsMargins(10, 10, 10, 10)
        ai_layout.setSpacing(10)

        info_group = QGroupBox("AI预测缓存配置")
        info_layout = QVBoxLayout(info_group)

        info_label = QLabel(
            "此选项卡用于配置AI预测系统的缓存策略。\n"
            "包括：启用缓存、缓存有效期(TTL)、最大缓存条目数等。\n\n"
            "点击下方按钮打开详细配置界面。"
        )
        info_label.setWordWrap(True)
        info_layout.addWidget(info_label)

        button_group = QGroupBox("操作")
        button_layout = QVBoxLayout(button_group)

        self.open_ai_config_btn = QPushButton("打开AI预测配置")
        self.open_ai_config_btn.clicked.connect(self._open_ai_prediction_config)
        button_layout.addWidget(self.open_ai_config_btn)

        self.clear_ai_cache_btn = QPushButton("清理AI预测缓存")
        self.clear_ai_cache_btn.clicked.connect(self._clear_ai_prediction_cache)
        button_layout.addWidget(self.clear_ai_cache_btn)

        self.reload_ai_config_btn = QPushButton("重新加载配置")
        self.reload_ai_config_btn.clicked.connect(self._reload_ai_prediction_config)
        button_layout.addWidget(self.reload_ai_config_btn)

        info_layout.addWidget(button_group)
        ai_layout.addWidget(info_group)

        self.ai_status_label = QLabel("就绪")
        self.ai_status_label.setStyleSheet("color: #6c757d;")
        ai_layout.addWidget(self.ai_status_label)

        ai_layout.addStretch()
        self.tab_widget.addTab(ai_tab, "AI预测配置")

    def _open_ai_prediction_config(self) -> None:
        """打开AI预测配置对话框"""
        try:
            from gui.dialogs.ai_prediction_config_dialog import AIPredictionConfigDialog

            dialog = AIPredictionConfigDialog(self)
            dialog.config_changed.connect(self._on_ai_config_changed_from_settings)
            dialog.exec_()
            self._reload_ai_prediction_config()

        except Exception as e:
            logger.error(f"打开AI预测配置失败: {e}")
            show_user_error(self, "错误", e, context='无法打开AI预测配置:', level='critical')

    def _on_ai_config_changed_from_settings(self, config_key: str, config_value: dict):
        """从设置对话框处理AI配置变更"""
        try:
            from core.services.ai_prediction_service import AIPredictionService
            from core.containers import get_service_container

            container = get_service_container()
            ai_service = container.get_service(AIPredictionService)

            if ai_service:
                ai_service.reload_config()
                logger.info(f"AI预测配置已更新并重新加载: {config_key}")
                self.ai_status_label.setText(f"配置已更新: {config_key}")
            else:
                self.ai_status_label.setText("AI预测服务未启动")

        except Exception as e:
            logger.error(f"处理AI配置变更失败: {e}")
            self.ai_status_label.setText(f"更新失败: {sanitize(e)}")

    def _clear_ai_prediction_cache(self) -> None:
        """清理AI预测缓存"""
        try:
            from core.services.ai_prediction_service import AIPredictionService
            from core.containers import get_service_container

            container = get_service_container()
            ai_service = container.get_service(AIPredictionService)

            if ai_service:
                from core.bool_parsing import receipt_ok as _rok_cc
                if not _rok_cc(ai_service.clear_cache(), none_ok=True):
                    QMessageBox.warning(self, "警告", "AI预测缓存清理失败")
                    return
                QMessageBox.information(self, "成功", "AI预测缓存已清理")
                self.ai_status_label.setText("缓存已清理")
            else:
                QMessageBox.warning(self, "警告", "AI预测服务未启动")

        except Exception as e:
            logger.error(f"清理AI预测缓存失败: {e}")
            show_user_error(self, "错误", e, context='清理缓存失败:', level='critical')

    def _reload_ai_prediction_config(self) -> None:
        """重新加载AI预测配置"""
        try:
            from core.services.ai_prediction_service import AIPredictionService
            from core.containers import get_service_container

            container = get_service_container()
            ai_service = container.get_service(AIPredictionService)

            if ai_service:
                ai_service.reload_config()
                config = ai_service.get_current_config()
                cache_config = config.get('cache_config', {})

                status_text = (
                    f"缓存: {'启用' if __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(cache_config.get('enable_cache', True), True) else '禁用'} | "
                    f"TTL: {cache_config.get('cache_ttl', 300)}秒 | "
                    f"最大条目: {cache_config.get('max_cache_size', 1000)}"
                )
                self.ai_status_label.setText(status_text)
            else:
                self.ai_status_label.setText("AI预测服务未启动")

        except Exception as e:
            logger.error(f"重新加载AI预测配置失败: {e}")
            self.ai_status_label.setText(f"加载失败: {sanitize(e)}")

    def _detect_gpu(self) -> None:
        """检测GPU状态"""
        try:
            from core.services.ai_prediction_service import AIPredictionService
            from core.containers import get_service_container

            container = get_service_container()
            ai_service = container.get_service(AIPredictionService)

            if ai_service:
                gpu_status = ai_service.get_gpu_status()

                if gpu_status['enabled']:
                    self.gpu_enabled_label.setText("已启用")
                    self.gpu_enabled_label.setStyleSheet("color: #28a745; font-weight: bold;")
                else:
                    self.gpu_enabled_label.setText("❌ 未启用")
                    self.gpu_enabled_label.setStyleSheet("color: #dc3545; font-weight: bold;")

                gpu_info = gpu_status.get('gpu_info', {})
                self.gpu_name_label.setText(gpu_info.get('name', '未知'))
                _mt = gpu_info.get('memory_total')
                self.gpu_memory_label.setText(
                    f"{_mt} MB" if isinstance(_mt, (int, float)) and _mt > 0 else "未知")

                tf_info = gpu_status.get('tensorflow_info', {})
                self.gpu_driver_label.setText(tf_info.get('cuda_version', '未知'))

                self.gpu_status_label.setText(f"状态: {'GPU已启用' if gpu_status['enabled'] else '使用CPU模式'}")
            else:
                self.gpu_enabled_label.setText("⚠️ 服务未初始化")
                self.gpu_name_label.setText("未知")
                self.gpu_memory_label.setText("未知")
                self.gpu_driver_label.setText("未知")
                self.gpu_status_label.setText("状态: AI预测服务未启动")

        except Exception as e:
            logger.error(f"检测GPU状态失败: {e}")
            self.gpu_enabled_label.setText("❌ 检测失败")
            self.gpu_status_label.setText("状态: 检测失败")

    def _apply_gpu_config(self) -> None:
        """应用GPU配置"""
        try:
            from core.services.ai_prediction_service import AIPredictionService
            from core.containers import get_service_container

            container = get_service_container()
            ai_service = container.get_service(AIPredictionService)

            mode = self.gpu_mode_combo.currentText()
            memory_fraction = self.memory_fraction_spin.value()
            inter_op_threads = self.inter_op_threads_spin.value()
            intra_op_threads = self.intra_op_threads_spin.value()
            mixed_precision = self.mixed_precision_checkbox.isChecked()

            if self.config_service:
                _ok = all([
                    self.config_service.set('gpu.mode', mode),
                    self.config_service.set('gpu.memory_fraction', memory_fraction),
                    self.config_service.set('gpu.inter_op_threads', inter_op_threads),
                    self.config_service.set('gpu.intra_op_threads', intra_op_threads),
                    self.config_service.set('gpu.mixed_precision', mixed_precision),
                ])
                if not _ok:
                    self.gpu_status_label.setText("状态: 配置保存失败（见日志）")
                    return
                logger.info("GPU配置已保存到配置服务")

            if ai_service and ai_service._gpu_manager:
                ai_service._gpu_manager.device_preference = mode.lower()
                ai_service._gpu_manager.config['memory_fraction'] = memory_fraction
                ai_service._gpu_manager.config['inter_op_threads'] = inter_op_threads
                ai_service._gpu_manager.config['intra_op_threads'] = intra_op_threads
                ai_service._gpu_manager.config['mixed_precision'] = mixed_precision

                success = ai_service._gpu_manager.configure_tensorflow_gpu()

                if success:
                    self.gpu_status_label.setText("状态: 配置已应用并保存")
                    self.gpu_status_label.setStyleSheet("""
                        QLabel {
                            background-color: #d1ecf1;
                            color: #0c5460;
                            border: 1px solid #bee5eb;
                            padding: 8px;
                            border-radius: 5px;
                            font-weight: bold;
                        }
                    """)
                    logger.info(f"GPU配置已应用: 模式={mode}, 显存分配={memory_fraction}")
                else:
                    self.gpu_status_label.setText("状态: 运行时配置失败")
                    self.gpu_status_label.setStyleSheet("""
                        QLabel {
                            background-color: #f8d7da;
                            color: #721c24;
                            border: 1px solid #f5c6cb;
                            padding: 8px;
                            border-radius: 5px;
                            font-weight: bold;
                        }
                    """)
            else:
                self.gpu_status_label.setText("状态: 已保存（GPU管理器未初始化）")
                logger.warning("GPU管理器未初始化，配置仅保存到配置服务")

        except Exception as e:
            logger.error(f"应用GPU配置失败: {e}")
            show_user_error(self, "错误", e, context='应用GPU配置失败:', level='critical')

    def _reset_gpu_config(self) -> None:
        """重置GPU配置为默认值"""
        try:
            self.gpu_mode_combo.setCurrentText("自动")
            self.memory_fraction_spin.setValue(0.8)
            self.inter_op_threads_spin.setValue(4)
            self.intra_op_threads_spin.setValue(4)
            self.mixed_precision_checkbox.setChecked(False)

            self._apply_gpu_config()
            logger.info("GPU配置已重置为默认值")

        except Exception as e:
            logger.error(f"重置GPU配置失败: {e}")
            show_user_error(self, "错误", e, context='重置GPU配置失败:', level='critical')

    def _apply_duckdb_config_to_manager(self, memory_gb: int, threads: int) -> bool:
        """R288：将 GUI 配置注入全局 DuckDBConnectionManager（真正生效）

        原实现走 DuckDBPerformanceOptimizer 在自建独立连接上 SET memory_limit/
        threads，该连接与业务连接池完全脱节（"配置假生效"——业务侧仍用默认值）。
        改为构建 manager 版 DuckDBConfig 并调用 apply_default_config：更新
        _default_config 并重建现有池，后续业务连接（get_pool config=None 分支）
        经 DuckDBConnectionPool._apply_config 对每个池连接真正 SET。
        """
        from core.database.duckdb_manager import get_connection_manager, DuckDBConfig
        cfg = DuckDBConfig(
            memory_limit=f"{memory_gb}GB",
            threads=str(threads),
        )
        return get_connection_manager().apply_default_config(cfg)

    def _apply_quick_duckdb_config(self) -> None:
        """应用快速DuckDB配置"""
        try:
            mode = self.performance_mode_combo.currentText()
            memory_gb = self.memory_limit_spin.value()
            threads = self.thread_count_spin.value()

            saved = False
            if self.config_service:
                from core.bool_parsing import receipt_ok as _rok_q
                saved = all(_rok_q(_r) for _r in [
                    self.config_service.set('duckdb.performance_mode', mode),
                    self.config_service.set('duckdb.memory_limit_gb', memory_gb),
                    self.config_service.set('duckdb.thread_count', threads),
                ])
                if saved:
                    logger.info("DuckDB配置已保存到配置服务")

            # R288 修复：原 DuckDBPerformanceOptimizer 在自建独立连接上 SET 配置，
            # 与业务连接池脱节（"假生效"）。改为注入全局 DuckDBConnectionManager，
            # 业务连接（get_pool config=None 分支）经 _apply_config 真正生效。
            from core.bool_parsing import receipt_ok as _rok_d
            success = _rok_d(self._apply_duckdb_config_to_manager(memory_gb, threads))

            if success:
                self.duckdb_status_label.setText(f"状态: 已应用{'并保存' if saved else '未保存'} {mode} (内存: {memory_gb}GB, 线程: {threads})")
                self.duckdb_status_label.setStyleSheet("""
                    QLabel {
                        background-color: #d1ecf1;
                        color: #0c5460;
                        border: 1px solid #bee5eb;
                        padding: 8px;
                        border-radius: 5px;
                        font-weight: bold;
                    }
                """)
                logger.info(f"DuckDB配置已应用: 内存={memory_gb}GB, 线程={threads}, 模式={mode}")
                saved_text = "已保存" if saved else "未保存（配置服务不可用或落盘失败，重启后恢复）"
                QMessageBox.information(self, "成功", f"DuckDB配置已应用，{saved_text}:\n模式: {mode}\n内存: {memory_gb}GB\n线程: {threads}")
            else:
                self.duckdb_status_label.setText("状态: 配置应用失败")
                QMessageBox.warning(self, "警告", "DuckDB配置应用失败，请检查日志")

        except Exception as e:
            logger.error(f"应用DuckDB快速配置失败: {e}")
            show_user_error(self, "错误", e, context='应用配置失败:', level='warning')

    def _reset_duckdb_config(self) -> None:
        """重置DuckDB配置为默认值"""
        try:
            self.performance_mode_combo.setCurrentIndex(0)
            self.memory_limit_spin.setValue(8)
            self.thread_count_spin.setValue(4)

            from core.bool_parsing import receipt_ok as _rok_r
            saved = bool(self.config_service) and all(_rok_r(_r) for _r in [
                self.config_service.set('duckdb.performance_mode', '自动优化 (推荐)'),
                self.config_service.set('duckdb.memory_limit_gb', 8),
                self.config_service.set('duckdb.thread_count', 4)])
            if not saved:
                logger.warning("DuckDB默认配置保存失败(配置服务不可用或落盘失败)")

            # R288 修复：见 _apply_duckdb_config_to_manager（注入全局 manager，业务池真正生效）
            from core.bool_parsing import receipt_ok as _rok_d2
            success = _rok_d2(self._apply_duckdb_config_to_manager(8, 4))

            if success:
                self.duckdb_status_label.setText("状态: 已重置并应用默认配置 (内存: 8GB, 线程: 4)")
                self.duckdb_status_label.setStyleSheet("""
                    QLabel {
                        background-color: #fff3cd;
                        color: #856404;
                        border: 1px solid #ffeaa7;
                        padding: 8px;
                        border-radius: 5px;
                        font-weight: bold;
                    }
                """)
                logger.info("DuckDB配置已重置并应用: 内存=8GB, 线程=4")
                if saved:
                    QMessageBox.information(self, "成功", "DuckDB配置已重置为默认值并应用:\n内存: 8GB\n线程: 4")
                else:
                    QMessageBox.warning(self, "部分成功", "DuckDB配置已应用(内存: 8GB, 线程: 4),但保存失败,重启后将丢失")
            else:
                self.duckdb_status_label.setText("状态: 重置失败")
                QMessageBox.warning(self, "警告", "DuckDB配置重置失败，请检查日志")

        except Exception as e:
            logger.error(f"重置DuckDB配置失败: {e}")
            show_user_error(self, "错误", e, context='重置配置失败:', level='warning')

    def _update_duckdb_status(self) -> None:
        """更新DuckDB状态显示"""
        try:
            # 检查DuckDB连接状态（连接池版本）
            from core.database.factorweave_analytics_db import FactorWeaveAnalyticsDB

            # 尝试连接数据库
            db = FactorWeaveAnalyticsDB()
            # 检查连接池状态
            _pool_status = db.get_pool_status() if hasattr(db, 'pool') else None
            _pool_ok = (isinstance(_pool_status, dict)
                        and not _pool_status.get('error')
                        and _pool_status.get('status') not in (
                            'error', 'failed', 'unknown', None)
                        and 'checked_out' in _pool_status
                        and 'pool_size' in _pool_status)
            if hasattr(db, 'pool') and db._check_connection() and _pool_ok:
                pool_status = _pool_status
                self.duckdb_status_label.setText(
                    f"状态: DuckDB连接池正常 (活跃: {pool_status.get('checked_out')}/{pool_status.get('pool_size')})"
                )
                self.duckdb_status_label.setStyleSheet("""
                    QLabel {
                        background-color: #d4edda;
                        color: #155724;
                        border: 1px solid #c3e6cb;
                        padding: 8px;
                        border-radius: 5px;
                        font-weight: bold;
                    }
                """)
            else:
                self.duckdb_status_label.setText("状态: DuckDB连接池异常")
                self.duckdb_status_label.setStyleSheet("""
                    QLabel {
                        background-color: #f8d7da;
                        color: #721c24;
                        border: 1px solid #f5c6cb;
                        padding: 8px;
                        border-radius: 5px;
                        font-weight: bold;
                    }
                """)

        except Exception as e:
            logger.error(f"更新DuckDB状态失败: {e}")
            self.duckdb_status_label.setText(f"状态: 检查失败 - {sanitize(e)}")

    def _create_buttons(self, layout: QVBoxLayout) -> None:
        """创建对话框按钮"""
        button_box = QDialogButtonBox(
            QDialogButtonBox.Ok | QDialogButtonBox.Cancel | QDialogButtonBox.Apply
        )

        self.ok_btn = button_box.button(QDialogButtonBox.Ok)
        self.cancel_btn = button_box.button(QDialogButtonBox.Cancel)
        self.apply_btn = button_box.button(QDialogButtonBox.Apply)

        self.ok_btn.setText("确定")
        self.cancel_btn.setText("取消")
        self.apply_btn.setText("应用")

        layout.addWidget(button_box)

        # 连接按钮信号
        button_box.accepted.connect(self._on_ok_clicked)
        button_box.rejected.connect(self.reject)
        self.apply_btn.clicked.connect(self._on_apply_clicked)

    def _connect_signals(self) -> None:
        """连接信号"""
        # 主题列表选择
        self.theme_list.currentItemChanged.connect(self._on_theme_selected)

        # 主题操作按钮
        self.preview_btn.clicked.connect(self._on_preview_theme)
        self.import_btn.clicked.connect(self._on_import_theme)
        self.export_btn.clicked.connect(self._on_export_theme)
        self.delete_btn.clicked.connect(self._on_delete_theme)
        self.rename_btn.clicked.connect(self._on_rename_theme)

        # 主题下拉框变化
        self.theme_combo.currentTextChanged.connect(
            self._on_theme_combo_changed)

    def _load_current_settings(self) -> None:
        """加载当前设置"""
        try:
            if self.config_service:
                # 加载基本设置
                config = self.config_service.get_all()

                # 设置当前主题
                if self.theme_service:
                    # ThemeManager使用current_theme属性而不是get_current_theme()方法
                    current_theme = str(self.theme_service.current_theme) if hasattr(self.theme_service, 'current_theme') else 'default'
                    if current_theme in [self.theme_combo.itemText(i) for i in range(self.theme_combo.count())]:
                        self.theme_combo.setCurrentText(current_theme)

                # 设置其他配置项
                appearance_config = config.get('appearance', {})
                self.font_size_spin.setValue(
                    appearance_config.get('font_size', 12))

                behavior_config = config.get('behavior', {})
                self.language_combo.setCurrentText(
                    behavior_config.get('language', '简体中文'))
                from core.bool_parsing import strict_bool as _sb
                self.auto_save_checkbox.setChecked(_sb(behavior_config.get('auto_save', True), True))
                self.auto_load_checkbox.setChecked(_sb(behavior_config.get('auto_load', False), False))

                data_config = config.get('data', {})
                self.update_interval_spin.setValue(
                    data_config.get('update_interval', 5))
                self.cache_size_spin.setValue(
                    data_config.get('cache_size', 1000))

                # 加载DuckDB配置
                duckdb_config = config.get('duckdb', {})
                if hasattr(self, 'performance_mode_combo'):
                    mode = duckdb_config.get('performance_mode', '自动优化 (推荐)')
                    index = self.performance_mode_combo.findText(mode)
                    if index >= 0:
                        self.performance_mode_combo.setCurrentIndex(index)

                    self.memory_limit_spin.setValue(
                        duckdb_config.get('memory_limit_gb', 8))
                    self.thread_count_spin.setValue(
                        duckdb_config.get('thread_count', 4))

                # 加载GPU配置
                gpu_config = config.get('gpu', {})
                if hasattr(self, 'gpu_mode_combo'):
                    gpu_mode = gpu_config.get('mode', '自动')
                    gpu_index = self.gpu_mode_combo.findText(gpu_mode)
                    if gpu_index >= 0:
                        self.gpu_mode_combo.setCurrentIndex(gpu_index)

                    self.memory_fraction_spin.setValue(
                        gpu_config.get('memory_fraction', 0.8))
                    self.inter_op_threads_spin.setValue(
                        gpu_config.get('inter_op_threads', 4))
                    self.intra_op_threads_spin.setValue(
                        gpu_config.get('intra_op_threads', 4))
                    self.mixed_precision_checkbox.setChecked(
                        _sb(gpu_config.get('mixed_precision', False), False))

        except Exception as e:
            logger.error(f"Failed to load current settings: {e}")

        # 更新DuckDB状态
        if hasattr(self, 'duckdb_status_label'):
            self._update_duckdb_status()

    def _on_theme_selected(self) -> None:
        """主题选择事件"""
        current_item = self.theme_list.currentItem()
        if not current_item:
            self.theme_content_edit.clear()
            return

        theme_name = current_item.text()
        if self.theme_service:
            try:
                theme_config = self.theme_service.get_theme_config(theme_name)
                if theme_config:
                    # 显示主题配置内容（智能格式化）
                    import json

                    # 判断主题类型
                    theme_type = theme_config.get('type', 'unknown')

                    if theme_type == 'qss' and 'content' in theme_config:
                        # QSS主题：直接显示样式表内容
                        qss_content = theme_config.get('content', '')
                        header = f"# 主题名称: {theme_name}\n# 类型: QSS样式表\n# 可以直接编辑下方内容并保存\n\n"
                        self.theme_content_edit.setPlainText(header + qss_content)

                    elif theme_type == 'json':
                        # JSON主题：需要特殊处理content字段
                        display_config = theme_config.copy()

                        # 如果content是字符串（QSS），提取出来单独显示
                        if isinstance(display_config.get('content'), str):
                            content_str = display_config.pop('content')

                            # 显示元数据
                            header = f"# 主题名称: {theme_name}\n# 类型: JSON主题（包含QSS样式）\n\n"
                            metadata = json.dumps(
                                display_config,
                                indent=4,
                                ensure_ascii=False,
                                sort_keys=True
                            )
                            separator = "\n\n" + "="*60 + "\n# QSS样式内容 (可编辑)\n" + "="*60 + "\n\n"

                            self.theme_content_edit.setPlainText(header + metadata + separator + content_str)
                        else:
                            # 纯JSON配置
                            header = f"# 主题名称: {theme_name}\n# 类型: JSON配置\n# 可以编辑下方JSON内容并保存\n\n"
                            content = json.dumps(
                                display_config,
                                indent=4,
                                ensure_ascii=False,
                                sort_keys=True
                            )
                            self.theme_content_edit.setPlainText(header + content)

                    else:
                        # 其他类型：标准JSON格式化
                        header = f"# 主题名称: {theme_name}\n# 类型: {theme_type}\n\n"
                        content = json.dumps(
                            theme_config,
                            indent=4,
                            ensure_ascii=False,
                            sort_keys=True
                        )
                        self.theme_content_edit.setPlainText(header + content)
                else:
                    self.theme_content_edit.setPlainText("主题配置不可用")
            except Exception as e:
                logger.error(f"加载主题配置失败: {e}", exc_info=True)
                self.theme_content_edit.setPlainText(f"加载主题配置失败: {e}")

    def _on_theme_combo_changed(self, theme_name: str) -> None:
        """主题下拉框变化事件"""
        # 同步选择主题列表中的项目
        for i in range(self.theme_list.count()):
            if self.theme_list.item(i).text() == theme_name:
                self.theme_list.setCurrentRow(i)
                break

    def _on_preview_theme(self) -> None:
        """预览主题"""
        current_item = self.theme_list.currentItem()
        if not current_item:
            QMessageBox.warning(self, "警告", "请先选择一个主题")
            return

        theme_name = current_item.text()
        if not self.theme_service:
            QMessageBox.warning(self, "不可用", "主题服务未接入，未预览主题。")
            return
        if self.theme_service:
            try:
                if self._original_theme is None:
                    self._original_theme = str(getattr(self.theme_service, 'current_theme', '') or '') or None
                self.theme_service.set_theme(theme_name)
                self._previewed_theme = theme_name
                self.theme_changed.emit(theme_name)
                self.theme_combo.setCurrentText(theme_name)

            except Exception as e:
                show_user_error(self, "错误", e, context='预览主题失败:', level='critical')

    def _on_import_theme(self) -> None:
        """导入主题"""
        file_path, _ = QFileDialog.getOpenFileName(
            self, "导入主题", "",
            "主题文件 (*.json *.qss);;所有文件 (*)"
        )

        if not file_path:
            return

        try:
            theme_name = os.path.splitext(os.path.basename(file_path))[0]

            # 导入主题
            if self.theme_service:
                result = self.theme_service.import_theme(file_path)

                if result:
                    QMessageBox.information(self, "成功", "主题导入成功！")
                    # 刷新主题列表
                    self._reload_theme_list()
                else:
                    QMessageBox.warning(self, "失败", "主题导入失败，请查看日志了解详情")
            else:
                QMessageBox.warning(self, "错误", "主题服务不可用")

        except Exception as e:
            show_user_error(self, "错误", e, context='导入主题失败:', level='critical')

    def _on_export_theme(self) -> None:
        """导出主题"""
        current_item = self.theme_list.currentItem()
        if not current_item:
            QMessageBox.warning(self, "警告", "请先选择一个主题")
            return

        theme_name = current_item.text()

        file_path, _ = QFileDialog.getSaveFileName(
            self, "导出主题", f"{theme_name}.json",
            "JSON文件 (*.json);;所有文件 (*)"
        )

        if not file_path:
            return

        try:
            if self.theme_service:
                result = self.theme_service.export_theme(theme_name, file_path)

                if result:
                    QMessageBox.information(self, "成功", f"主题已导出到:\n{file_path}")
                else:
                    QMessageBox.warning(self, "失败", "主题导出失败，请查看日志了解详情")
            else:
                QMessageBox.warning(self, "错误", "主题服务不可用")

        except Exception as e:
            show_user_error(self, "错误", e, context='导出主题失败:', level='critical')

    def _on_delete_theme(self) -> None:
        """删除主题"""
        current_item = self.theme_list.currentItem()
        if not current_item:
            QMessageBox.warning(self, "警告", "请先选择一个主题")
            return

        theme_name = current_item.text()

        reply = QMessageBox.question(
            self, "确认删除",
            f"确定要删除主题 '{theme_name}' 吗？",
            QMessageBox.Yes | QMessageBox.No
        )

        if reply == QMessageBox.Yes:
            try:
                if self.theme_service:
                    if not self.theme_service.delete_theme(theme_name):
                        QMessageBox.warning(self, "失败", f"主题 '{theme_name}' 删除失败")
                        return
                    QMessageBox.information(self, "成功", f"主题 '{theme_name}' 已删除")
                    # 刷新主题列表
                    self._reload_theme_list()
                else:
                    QMessageBox.warning(self, "错误", "主题服务不可用")

            except Exception as e:
                show_user_error(self, "错误", e, context='删除主题失败:', level='critical')

    def _on_rename_theme(self) -> None:
        """重命名主题"""
        current_item = self.theme_list.currentItem()
        if not current_item:
            QMessageBox.warning(self, "警告", "请先选择一个主题")
            return

        old_name = current_item.text()

        new_name, ok = QInputDialog.getText(
            self, "重命名主题", "请输入新的主题名称:",
            QLineEdit.Normal, old_name
        )

        if ok and new_name and new_name != old_name:
            try:
                if self.theme_service:
                    result = self.theme_service.rename_theme(old_name, new_name)

                    if result:
                        QMessageBox.information(self, "成功", f"主题已重命名:\n{old_name} → {new_name}")
                        # 刷新主题列表
                        self._reload_theme_list()
                    else:
                        QMessageBox.warning(self, "失败", "主题重命名失败，请查看日志了解详情")
                else:
                    QMessageBox.warning(self, "错误", "主题服务不可用")

            except Exception as e:
                show_user_error(self, "错误", e, context='重命名主题失败:', level='critical')

    def _reload_theme_list(self):
        """刷新主题列表"""
        if not self.theme_service:
            return

        try:
            # 保存当前选择
            current_theme = None
            current_item = self.theme_list.currentItem()
            if current_item:
                current_theme = current_item.text()

            # 重新加载主题列表
            themes = self.theme_service.get_available_themes()
            theme_names = list(themes.keys()) if isinstance(themes, dict) else themes

            # 更新列表控件
            self.theme_list.clear()
            self.theme_list.addItems(theme_names)

            # 更新下拉框
            self.theme_combo.clear()
            self.theme_combo.addItems(theme_names)

            # 恢复选择
            if current_theme and current_theme in theme_names:
                for i in range(self.theme_list.count()):
                    if self.theme_list.item(i).text() == current_theme:
                        self.theme_list.setCurrentRow(i)
                        break

                idx = self.theme_combo.findText(current_theme)
                if idx >= 0:
                    self.theme_combo.setCurrentIndex(idx)

            logger.info(f"主题列表已刷新，共 {len(theme_names)} 个主题")

        except Exception as e:
            logger.error(f"刷新主题列表失败: {e}")

    def reject(self) -> None:
        # 取消时回滚主题预览（此前预览即永久生效）
        if self._previewed_theme and self.theme_service and self._original_theme \
                and self._previewed_theme != self._original_theme:
            try:
                self.theme_service.set_theme(self._original_theme)
                self.theme_changed.emit(self._original_theme)
            except Exception as e:
                logger.warning(f"回滚主题预览失败: {e}")
        self._previewed_theme = None
        super().reject()

    def _on_apply_clicked(self) -> None:
        """应用设置"""
        try:
            if self._apply_settings():
                QMessageBox.information(self, "设置", "设置已应用")
        except Exception as e:
            show_user_error(self, "错误", e, context='应用设置失败:', level='critical')

    def _on_ok_clicked(self) -> None:
        """确定按钮点击"""
        try:
            if self._apply_settings():
                self.accept()
        except Exception as e:
            show_user_error(self, "错误", e, context='保存设置失败:', level='critical')

    def _apply_settings(self) -> bool:
        """应用设置"""
        if not self.config_service:
            raise RuntimeError("配置服务未接入，设置未保存")

        settings = {
            'appearance': {
                'theme': self.theme_combo.currentText(),
                'font_size': self.font_size_spin.value()
            },
            'behavior': {
                'language': self.language_combo.currentText(),
                'auto_save': self.auto_save_checkbox.isChecked(),
                'auto_load': self.auto_load_checkbox.isChecked()
            },
            'data': {
                'update_interval': self.update_interval_spin.value(),
                'cache_size': self.cache_size_spin.value()
            },
            'duckdb': {
                'performance_mode': self.performance_mode_combo.currentText(),
                'memory_limit_gb': self.memory_limit_spin.value(),
                'thread_count': self.thread_count_spin.value()
            },
            'gpu': {
                'mode': self.gpu_mode_combo.currentText(),
                'memory_fraction': self.memory_fraction_spin.value(),
                'inter_op_threads': self.inter_op_threads_spin.value(),
                'intra_op_threads': self.intra_op_threads_spin.value(),
                'mixed_precision': self.mixed_precision_checkbox.isChecked()
            }
        }

        _save_failures = []
        from core.bool_parsing import receipt_ok as _rok_save
        for category, config in settings.items():
            for key, value in config.items():
                # 回执判定:保存返 'false'/失败dict 不得弹成功
                if not _rok_save(self.config_service.set(f'{category}.{key}', value)):
                    _save_failures.append(f'{category}.{key}')
        if _save_failures:
            from core.utils.user_error import show_user_error
            show_user_error(
                self, "设置保存失败",
                RuntimeError(f"{len(_save_failures)} 项配置未落盘"),
                context="以下设置保存失败: " + ", ".join(_save_failures[:8]),
                level="warning")
            return False

        _apply_failures = []
        if self.theme_service and self.theme_combo.currentText():
            theme_name = self.theme_combo.currentText()
            from core.bool_parsing import receipt_ok as _rok_theme
            if not _rok_theme(self.theme_service.set_theme(theme_name), none_ok=True):
                _apply_failures.append('主题应用失败')
            else:
                self.theme_changed.emit(theme_name)
        if not self._apply_cache_config(settings.get('data', {})):
            _apply_failures.append('缓存配置未应用(服务未接入或失败)')
        _apply_failures.extend(self._apply_runtime_configs(settings))

        # 字体大小真应用到应用字体（此前只存不用）
        try:
            from PyQt5.QtWidgets import QApplication
            app = QApplication.instance()
            if app is not None:
                font = app.font()
                font.setPointSize(int(settings['appearance']['font_size']))
                app.setFont(font)
        except Exception as e:
            logger.warning(f"应用字体大小失败: {e}")
            _apply_failures.append('字体大小应用失败')
        if _apply_failures:
            from core.utils.user_error import show_user_error
            show_user_error(
                self, "设置部分未应用",
                RuntimeError("配置已保存,但运行时应用未全部成功"),
                context="未应用: " + ", ".join(_apply_failures),
                level="warning")
            return False
        self._original_theme = self.theme_combo.currentText() or self._original_theme
        self._previewed_theme = None
        self.settings_applied.emit(settings)
        return True

    def _apply_cache_config(self, data_config: dict) -> bool:
        """应用缓存配置到CacheService"""
        try:
            from core.containers import get_service_container
            from core.services.cache_service import CacheService

            container = get_service_container()
            if container and container.is_registered(CacheService):
                cache_service = container.resolve(CacheService)
                cache_size_mb = data_config.get('cache_size', 1000)
                # max_size语义为条目数:MB按约1KB/条估算并明示,不冒充字节上限
                cache_size = int(cache_size_mb * 1024)
                _r = cache_service.update_config({'max_size': cache_size})
                from core.bool_parsing import receipt_ok as _rok_cache
                if not _rok_cache(_r, none_ok=True):
                    return False
                logger.info(f"缓存配置已应用: 约{cache_size} 条目(按{cache_size_mb}MB估算)")
                return True
            return False
        except Exception as e:
            logger.warning(f"应用缓存配置失败: {e}")
            return False

    def _apply_runtime_configs(self, settings: dict) -> list:
        """应用运行时配置（DuckDB和GPU）,返回失败清单不假成功"""
        _fails = []
        if not self._apply_duckdb_runtime_config(settings.get('duckdb', {})):
            _fails.append('DuckDB运行时配置未应用')
        if not self._apply_gpu_runtime_config(settings.get('gpu', {})):
            _fails.append('GPU运行时配置未应用(服务未接入或失败)')
        if not _fails:
            logger.info("运行时配置已应用")
        return _fails

    def _apply_duckdb_runtime_config(self, duckdb_config: dict) -> bool:
        """应用DuckDB运行时配置"""
        try:
            mode = duckdb_config.get('performance_mode', '自动优化 (推荐)')
            memory_gb = duckdb_config.get('memory_limit_gb', 8)
            threads = duckdb_config.get('thread_count', 4)

            # R288 修复：见 _apply_duckdb_config_to_manager（注入全局 manager，业务池真正生效）
            from core.bool_parsing import receipt_ok as _rok_d
            success = _rok_d(self._apply_duckdb_config_to_manager(memory_gb, threads))

            if success:
                logger.info(f"DuckDB运行时配置已应用: 内存={memory_gb}GB, 线程={threads}, 模式={mode}")
                return True
            logger.warning(f"DuckDB运行时配置应用失败")
            return False
        except Exception as e:
            logger.warning(f"应用DuckDB运行时配置失败: {e}")
            return False

    def _apply_gpu_runtime_config(self, gpu_config: dict) -> bool:
        """应用GPU运行时配置"""
        try:
            from core.services.ai_prediction_service import AIPredictionService
            from core.containers import get_service_container

            container = get_service_container()
            ai_service = container.get_service(AIPredictionService)

            if ai_service and ai_service._gpu_manager:
                mode = gpu_config.get('mode', '自动')
                memory_fraction = gpu_config.get('memory_fraction', 0.8)
                inter_op_threads = gpu_config.get('inter_op_threads', 4)
                intra_op_threads = gpu_config.get('intra_op_threads', 4)
                mixed_precision = gpu_config.get('mixed_precision', False)

                ai_service._gpu_manager.device_preference = mode.lower()
                ai_service._gpu_manager.config['memory_fraction'] = memory_fraction
                ai_service._gpu_manager.config['inter_op_threads'] = inter_op_threads
                ai_service._gpu_manager.config['intra_op_threads'] = intra_op_threads
                ai_service._gpu_manager.config['mixed_precision'] = mixed_precision

                ai_service._gpu_manager.configure_tensorflow_gpu()
                logger.info(f"GPU运行时配置已应用: 模式={mode}")
                return True
            logger.warning("GPU服务未接入,配置已保存未运行时应用")
            return False
        except Exception as e:
            logger.warning(f"应用GPU运行时配置失败: {e}")
            return False


def show_settings_dialog(parent: Optional[QWidget] = None,
                         theme_service=None, config_service=None) -> None:
    """显示设置对话框"""
    dialog = SettingsDialog(parent, theme_service, config_service)
    dialog.exec_()
