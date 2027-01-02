"""
LLM配置对话框

提供统一的LLM配置界面，支持多个大模型提供商
"""

from PyQt5.QtWidgets import (
    QVBoxLayout, QHBoxLayout, QTabWidget,
    QGroupBox, QFormLayout, QComboBox, QLineEdit,
    QPushButton, QLabel, QSpinBox, QDoubleSpinBox,
    QCheckBox, QTextEdit, QMessageBox, QTableWidget,
    QTableWidgetItem, QHeaderView, QSplitter, QFrame
)
from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtGui import QFont
from loguru import logger
from typing import Optional, Dict, Any

from .base_dialog import BaseDialog
from core.utils.user_error import show_user_error

try:
    from core.services.llm_config_service import (
        LLMConfigService, LLMProvider, LLMConfig, LLMProviderInfo
    )
except ImportError:
    logger.warning("LLM配置服务导入失败")
    LLMConfigService = None
    LLMProvider = None
    LLMConfig = None
    LLMProviderInfo = None


class LLMConfigDialog(BaseDialog):
    """LLM配置对话框"""

    config_updated = pyqtSignal()

    def __init__(self, parent=None, llm_config_service=None):
        """
        初始化LLM配置对话框

        Args:
            parent: 父窗口
            llm_config_service: LLM配置服务
        """
        self.llm_config_service = llm_config_service
        self.current_provider = None
        self.current_config = None

        super().__init__(
            parent,
            title="LLM配置",
            min_size=(900, 700),
            settings_key="LLMConfigDialog"
        )

        self.setup_ui()
        self.load_current_config()

    def setup_ui(self):
        """设置UI"""
        layout = QVBoxLayout(self)

        # 标题
        title_label = QLabel("大语言模型配置")
        title_font = QFont()
        title_font.setPointSize(16)
        title_font.setBold(True)
        title_label.setFont(title_font)
        title_label.setAlignment(Qt.AlignCenter)
        layout.addWidget(title_label)

        # 创建选项卡
        tab_widget = QTabWidget()

        # 配置选项卡
        config_tab = self.create_config_tab()
        tab_widget.addTab(config_tab, "配置")

        # 提供商信息选项卡
        info_tab = self.create_provider_info_tab()
        tab_widget.addTab(info_tab, "提供商信息")

        # 测试连接选项卡
        test_tab = self.create_test_tab()
        tab_widget.addTab(test_tab, "测试连接")

        layout.addWidget(tab_widget)

        # 按钮
        button_layout = QHBoxLayout()

        self.test_btn = QPushButton("测试连接")
        self.test_btn.clicked.connect(self.test_connection)

        self.save_btn = QPushButton("保存配置")
        self.save_btn.clicked.connect(self.save_config)

        self.apply_btn = QPushButton("应用")
        self.apply_btn.clicked.connect(self.apply_config)

        close_btn = QPushButton("关闭")
        close_btn.clicked.connect(self.accept)

        button_layout.addWidget(self.test_btn)
        button_layout.addWidget(self.save_btn)
        button_layout.addWidget(self.apply_btn)
        button_layout.addStretch()
        button_layout.addWidget(close_btn)

        layout.addLayout(button_layout)

    def create_config_tab(self):
        """创建配置选项卡"""
        widget = QFrame()
        layout = QVBoxLayout(widget)

        # 提供商选择
        provider_group = QGroupBox("提供商选择")
        provider_layout = QFormLayout(provider_group)

        self.provider_combo = QComboBox()
        if self.llm_config_service:
            providers = self.llm_config_service.get_all_providers()
            for provider_info in providers:
                self.provider_combo.addItem(
                    f"{provider_info.name} - {provider_info.description}",
                    provider_info.provider
                )
        provider_layout.addRow("选择提供商:", self.provider_combo)
        self.provider_combo.currentIndexChanged.connect(self.on_provider_changed)

        # 当前提供商显示
        self.current_provider_label = QLabel("未选择提供商")
        provider_layout.addRow("当前提供商:", self.current_provider_label)

        layout.addWidget(provider_group)

        # API配置
        api_group = QGroupBox("API配置")
        api_layout = QFormLayout(api_group)

        self.api_key_edit = QLineEdit()
        self.api_key_edit.setEchoMode(QLineEdit.Password)
        self.api_key_edit.setPlaceholderText("输入API密钥")
        api_layout.addRow("API密钥*:", self.api_key_edit)

        self.api_secret_edit = QLineEdit()
        self.api_secret_edit.setEchoMode(QLineEdit.Password)
        self.api_secret_edit.setPlaceholderText("输入API密钥（如果需要）")
        api_layout.addRow("API密钥:", self.api_secret_edit)

        self.base_url_edit = QLineEdit()
        self.base_url_edit.setPlaceholderText("输入自定义API地址（可选）")
        api_layout.addRow("API地址:", self.base_url_edit)

        self.proxy_edit = QLineEdit()
        self.proxy_edit.setPlaceholderText("输入代理地址（可选，如：http://127.0.0.1:7890）")
        api_layout.addRow("代理:", self.proxy_edit)

        layout.addWidget(api_group)

        # 模型配置
        model_group = QGroupBox("模型配置")
        model_layout = QFormLayout(model_group)

        self.model_combo = QComboBox()
        model_layout.addRow("模型:", self.model_combo)

        self.temperature_spin = QDoubleSpinBox()
        self.temperature_spin.setRange(0.0, 2.0)
        self.temperature_spin.setSingleStep(0.1)
        self.temperature_spin.setValue(0.7)
        model_layout.addRow("温度:", self.temperature_spin)

        self.max_tokens_spin = QSpinBox()
        self.max_tokens_spin.setRange(100, 32000)
        self.max_tokens_spin.setValue(2000)
        model_layout.addRow("最大Token数:", self.max_tokens_spin)

        self.timeout_spin = QSpinBox()
        self.timeout_spin.setRange(5, 120)
        self.timeout_spin.setValue(30)
        self.timeout_spin.setSuffix(" 秒")
        model_layout.addRow("超时时间:", self.timeout_spin)

        layout.addWidget(model_group)

        # 高级配置
        advanced_group = QGroupBox("高级配置")
        advanced_layout = QFormLayout(advanced_group)

        self.enabled_check = QCheckBox("启用此提供商")
        self.enabled_check.setChecked(True)
        advanced_layout.addRow("", self.enabled_check)

        self.extra_params_edit = QTextEdit()
        self.extra_params_edit.setPlaceholderText('{"key": "value"}')
        self.extra_params_edit.setMaximumHeight(100)
        advanced_layout.addRow("额外参数 (JSON):", self.extra_params_edit)

        layout.addWidget(advanced_group)

        return widget

    def create_provider_info_tab(self):
        """创建提供商信息选项卡"""
        widget = QFrame()
        layout = QVBoxLayout(widget)

        # 提供商列表
        self.provider_table = QTableWidget()
        self.provider_table.setColumnCount(5)
        self.provider_table.setHorizontalHeaderLabels([
            "提供商", "描述", "默认模型", "文档", "定价"
        ])
        self.provider_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.provider_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.provider_table.setSelectionMode(QTableWidget.SingleSelection)

        if self.llm_config_service:
            providers = self.llm_config_service.get_all_providers()
            self.provider_table.setRowCount(len(providers))

            for row, provider_info in enumerate(providers):
                self.provider_table.setItem(row, 0, QTableWidgetItem(provider_info.name))
                self.provider_table.setItem(row, 1, QTableWidgetItem(provider_info.description))
                self.provider_table.setItem(row, 2, QTableWidgetItem(provider_info.default_model))
                self.provider_table.setItem(row, 3, QTableWidgetItem("查看" if provider_info.documentation_url else ""))
                self.provider_table.setItem(row, 4, QTableWidgetItem("查看" if provider_info.pricing_url else ""))

        self.provider_table.itemDoubleClicked.connect(self.on_provider_info_clicked)

        layout.addWidget(self.provider_table)

        return widget

    def create_test_tab(self):
        """创建测试连接选项卡"""
        widget = QFrame()
        layout = QVBoxLayout(widget)

        # 测试配置
        test_group = QGroupBox("连接测试")
        test_layout = QFormLayout(test_group)

        self.test_provider_combo = QComboBox()
        self.test_provider_combo.addItem("未接入(请用下方测试全部)")
        self.test_provider_combo.setEnabled(False)
        test_layout.addRow("选择提供商:", self.test_provider_combo)

        self.test_model_label = QLabel("未接入")
        test_layout.addRow("模型:", self.test_model_label)

        self.test_result_edit = QTextEdit()
        self.test_result_edit.setReadOnly(True)
        self.test_result_edit.setMaximumHeight(200)
        test_layout.addRow("测试结果:", self.test_result_edit)

        layout.addWidget(test_group)

        # 快速测试按钮
        quick_test_layout = QHBoxLayout()

        test_all_btn = QPushButton("测试所有已配置的提供商")
        test_all_btn.clicked.connect(self.test_all_providers)
        quick_test_layout.addWidget(test_all_btn)

        clear_results_btn = QPushButton("清除结果")
        clear_results_btn.clicked.connect(self.clear_test_results)
        quick_test_layout.addWidget(clear_results_btn)

        layout.addLayout(quick_test_layout)

        return widget


    def _clear_secret_fields(self):
        self.api_key_edit.clear()
        self.api_secret_edit.clear()
        self.proxy_edit.clear()
        self.extra_params_edit.clear()
        self.current_config = None

    def _apply_config_to_form(self, config):
        self.current_config = config
        self.api_key_edit.setText(getattr(config, 'api_key', '') or "")
        self.api_secret_edit.setText(getattr(config, 'api_secret', '') or "")
        self.base_url_edit.setText(getattr(config, 'base_url', '') or "")
        self.proxy_edit.setText(getattr(config, 'proxy', '') or "")
        self.temperature_spin.setValue(getattr(config, 'temperature', 0.7))
        self.max_tokens_spin.setValue(getattr(config, 'max_tokens', 2000))
        self.timeout_spin.setValue(getattr(config, 'timeout', 30))
        self.enabled_check.setChecked(__import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(getattr(config, 'enabled', True), default=False))  # enabled垃圾值fail-closed不假启用;缺失才默认启用
        model = getattr(config, 'model', '') or ""
        if model:
            if self.model_combo.findText(model) < 0:
                self.model_combo.addItem(model)
            self.model_combo.setCurrentText(model)
        extra = getattr(config, 'extra_params', None)
        if extra:
            import json
            self.extra_params_edit.setText(json.dumps(extra, indent=2, ensure_ascii=False))
        else:
            self.extra_params_edit.clear()

    def load_current_config(self):
        if not self.llm_config_service:
            return
        current_provider = self.llm_config_service.get_current_provider()
        if current_provider:
            idx = self.provider_combo.findData(current_provider)
            if idx >= 0:
                self.provider_combo.setCurrentIndex(idx)
            # on_provider_changed 已按该提供商加载/清空（含 model 回填）
            self.on_provider_changed(self.provider_combo.currentIndex())
        elif self.provider_combo.count():
            self.on_provider_changed(self.provider_combo.currentIndex())


    def on_provider_changed(self, index):
        """切换提供商：先清上一家密钥，再加载本家已存配置，防串户。"""
        if not self.llm_config_service:
            self._clear_secret_fields()
            return
        provider = self.provider_combo.itemData(index)
        if not provider:
            self.current_provider = None
            self._clear_secret_fields()
            return
        self.current_provider = provider
        self._clear_secret_fields()
        self.base_url_edit.clear()
        provider_info = self.llm_config_service.get_provider_info(provider)
        if provider_info:
            self.current_provider_label.setText(provider_info.name)
            self.model_combo.clear()
            self.model_combo.addItems(provider_info.models or [])
            if provider_info.default_model:
                self.model_combo.setCurrentText(provider_info.default_model)
            if provider_info.base_url:
                self.base_url_edit.setText(provider_info.base_url)
            self.api_secret_edit.setEnabled(bool(getattr(provider_info, 'requires_api_secret', False)))
        config = self.llm_config_service.get_config(provider)
        if config:
            self._apply_config_to_form(config)
        else:
            # 无已存配置：恢复默认非密钥项，密钥保持空
            self.temperature_spin.setValue(0.7)
            self.max_tokens_spin.setValue(2000)
            self.timeout_spin.setValue(30)
            self.enabled_check.setChecked(True)

    def save_config(self):
        """保存配置"""
        if not self.llm_config_service or not self.current_provider:
            QMessageBox.warning(self, "警告", "请先选择提供商")
            return

        api_key = self.api_key_edit.text().strip()
        if not api_key:
            QMessageBox.warning(self, "警告", "API密钥不能为空")
            return

        try:
            config = LLMConfig(
                provider=self.current_provider,
                api_key=api_key,
                api_secret=self.api_secret_edit.text().strip() or None,
                base_url=self.base_url_edit.text().strip() or None,
                model=self.model_combo.currentText(),
                temperature=self.temperature_spin.value(),
                max_tokens=self.max_tokens_spin.value(),
                timeout=self.timeout_spin.value(),
                enabled=self.enabled_check.isChecked(),
                proxy=self.proxy_edit.text().strip() or None
            )

            # 解析额外参数
            extra_params_text = self.extra_params_edit.toPlainText().strip()
            if extra_params_text:
                import json
                _ep = json.loads(extra_params_text)
                if not isinstance(_ep, dict):
                    raise ValueError('extra_params必须是JSON对象')
                config.extra_params = _ep

            # 保存配置(查返回值,失败不报成功)
            if self.llm_config_service.set_config(config) is False:
                raise RuntimeError('LLM配置保存返回失败')

            if __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(getattr(config, 'enabled', False)):
                if self.llm_config_service.set_current_provider(self.current_provider) is False:
                    raise RuntimeError('切换当前提供商返回失败')
                QMessageBox.information(self, "成功", "LLM配置保存成功")
            else:
                QMessageBox.information(self, "成功", "LLM配置已保存但未启用,未切换当前提供商")
            self.config_updated.emit()

        except Exception as e:
            logger.error(f"保存LLM配置失败: {e}")
            show_user_error(self, "错误", e, context='保存配置失败:', level='critical')

    def apply_config(self):
        """应用配置"""
        self.save_config()

    def test_connection(self):
        """测试连接"""
        if not self.llm_config_service or not self.current_provider:
            QMessageBox.warning(self, "警告", "请先选择提供商")
            return

        api_key = self.api_key_edit.text().strip()
        if not api_key:
            QMessageBox.warning(self, "警告", "API密钥不能为空")
            return

        try:
            # 创建临时配置进行测试
            config = LLMConfig(
                provider=self.current_provider,
                api_key=api_key,
                api_secret=self.api_secret_edit.text().strip() or None,
                base_url=self.base_url_edit.text().strip() or None,
                model=self.model_combo.currentText(),
                temperature=self.temperature_spin.value(),
                max_tokens=self.max_tokens_spin.value(),
                timeout=self.timeout_spin.value(),
                enabled=self.enabled_check.isChecked(),
                proxy=self.proxy_edit.text().strip() or None
            )

            # 测试不落盘：仅内存注入待测配置，测后恢复原配置
            _configs = getattr(self.llm_config_service, '_configs', None)
            _had_old = isinstance(_configs, dict) and self.current_provider in _configs
            _old = _configs.get(self.current_provider) if isinstance(_configs, dict) else None
            if not isinstance(_configs, dict):
                QMessageBox.warning(self, "不可用", "服务不支持免落盘测试，请先保存配置再测试已存配置。")
                return
            _configs[self.current_provider] = config
            try:
                result = self.llm_config_service.test_connection(self.current_provider)
            finally:
                if _had_old:
                    _configs[self.current_provider] = _old
                else:
                    _configs.pop(self.current_provider, None)

            # 显示结果
            self.test_result_edit.clear()
            if __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(result.get('success')):
                self.test_result_edit.appendPlainText(f"连接成功\n")
                self.test_result_edit.appendPlainText(f"模型: {result.get('model', 'N/A')}\n")
                self.test_result_edit.appendPlainText(f"响应: {result.get('response', 'N/A')[:100]}...")
                QMessageBox.information(self, "成功", "连接测试成功")
            else:
                self.test_result_edit.appendPlainText(f"❌ 连接失败\n")
                self.test_result_edit.appendPlainText(f"错误: {result.get('error', '未知错误')}\n")
                QMessageBox.warning(self, "失败", f"连接测试失败: {result.get('error', '未知错误')}")

        except Exception as e:
            logger.error(f"测试连接失败: {e}")
            show_user_error(self, "错误", e, context='测试连接失败:', level='critical')

    def test_all_providers(self):
        """测试所有已配置的提供商"""
        if not self.llm_config_service:
            return

        providers = self.llm_config_service.get_available_providers()
        if not providers:
            QMessageBox.information(self, "提示", "没有已配置的提供商")
            return

        self.test_result_edit.clear()
        self.test_result_edit.appendPlainText("开始测试所有已配置的提供商...\n\n")

        success_count = 0
        for provider in providers:
            result = self.llm_config_service.test_connection(provider)
            if __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(result.get('success')):
                self.test_result_edit.appendPlainText(f"{provider.value}: 成功\n")
                success_count += 1
            else:
                self.test_result_edit.appendPlainText(f"❌ {provider.value}: 失败 - {result.get('error', '未知错误')}\n")

        self.test_result_edit.appendPlainText(f"\n测试完成: {success_count}/{len(providers)} 成功")

    def clear_test_results(self):
        """清除测试结果"""
        self.test_result_edit.clear()

    def on_provider_info_clicked(self, item):
        """提供商信息被点击"""
        row = item.row()
        if not self.llm_config_service:
            return

        providers = self.llm_config_service.get_all_providers()
        if row < len(providers):
            provider_info = providers[row]

            if item.column() == 3 and provider_info.documentation_url:
                import webbrowser
                webbrowser.open(provider_info.documentation_url)
            elif item.column() == 4 and provider_info.pricing_url:
                import webbrowser
                webbrowser.open(provider_info.pricing_url)
