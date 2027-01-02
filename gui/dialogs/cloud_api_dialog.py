"""
云端API管理对话框
用于API配置、节点注册和任务同步
"""

from PyQt5.QtWidgets import (QVBoxLayout, QHBoxLayout, QTabWidget,
                             QTableWidget, QTableWidgetItem, QPushButton,
                             QLabel, QLineEdit, QTextEdit, QGroupBox,
                             QFormLayout, QSpinBox, QCheckBox, QComboBox,
                             QProgressBar, QMessageBox, QHeaderView,
                             QSplitter, QFrame, QListWidget, QListWidgetItem)
from PyQt5.QtCore import Qt, QTimer, pyqtSignal, QThread
from PyQt5.QtGui import QFont
import json
import requests
import time

from .base_dialog import BaseDialog


class CloudApiDialog(BaseDialog):
    """云端API管理对话框"""

    api_connected = pyqtSignal(str)
    api_disconnected = pyqtSignal(str)
    task_completed = pyqtSignal(dict)

    def __init__(self, parent=None):
        super().__init__(
            parent,
            title="云端API管理器",
            size=(1000, 700),
            settings_key="CloudApiDialog"
        )

        # API配置
        self.api_configs = {}
        self.sync_timer = QTimer(self)
        self.sync_timer.timeout.connect(self.sync_data)

        self.setup_ui()
        self.connect_signals()
        self.load_default_configs()

    def setup_ui(self):
        """设置UI"""
        layout = QVBoxLayout(self)

        # 标题
        title_label = QLabel("云端API管理器（未接入：整页禁用）")
        title_font = QFont()
        title_font.setPointSize(16)
        title_font.setBold(True)
        title_label.setFont(title_font)
        title_label.setAlignment(Qt.AlignCenter)
        layout.addWidget(title_label)
        _banner = QLabel("⚠ 云端API后端未接入：连接测试/节点注册/同步/心跳/监控均为桩实现，相关操作已禁用，不会假报成功。")
        _banner.setWordWrap(True); layout.addWidget(_banner)

        # 创建选项卡
        tab_widget = QTabWidget()
        self._cloud_tab_widget = tab_widget
        tab_widget.setEnabled(False)

        # API配置选项卡
        config_tab = self.create_config_tab()
        tab_widget.addTab(config_tab, "API配置")

        # 节点注册选项卡
        register_tab = self.create_register_tab()
        tab_widget.addTab(register_tab, "节点注册")

        # 任务同步选项卡
        sync_tab = self.create_sync_tab()
        tab_widget.addTab(sync_tab, "任务同步")

        # 监控面板选项卡
        monitor_tab = self.create_monitor_tab()
        tab_widget.addTab(monitor_tab, "监控面板")

        layout.addWidget(tab_widget)

        # 按钮
        button_layout = QHBoxLayout()

        self.test_connection_btn = QPushButton("测试连接（未接入）")
        self.test_connection_btn.setEnabled(False)
        self.start_sync_btn = QPushButton("开始同步（未接入）")
        self.start_sync_btn.setEnabled(False)
        self.stop_sync_btn = QPushButton("停止同步")
        self.stop_sync_btn.setEnabled(False)
        close_btn = QPushButton("关闭")

        button_layout.addWidget(self.test_connection_btn)
        button_layout.addWidget(self.start_sync_btn)
        button_layout.addWidget(self.stop_sync_btn)
        button_layout.addStretch()
        button_layout.addWidget(close_btn)

        layout.addLayout(button_layout)

        # 连接按钮信号
        self.test_connection_btn.clicked.connect(self.test_connection)
        self.start_sync_btn.clicked.connect(self.start_sync)
        self.stop_sync_btn.clicked.connect(self.stop_sync)
        close_btn.clicked.connect(self.accept)

    def create_config_tab(self):
        """创建API配置选项卡"""
        widget = QFrame()
        layout = QVBoxLayout(widget)

        # API服务器配置
        server_group = QGroupBox("API服务器配置")
        server_layout = QFormLayout(server_group)

        self.api_url_edit = QLineEdit()
        self.api_url_edit.setEnabled(False)
        self.api_url_edit.setPlaceholderText("未接入后端，无API地址")
        server_layout.addRow("API地址:", self.api_url_edit)

        self.api_key_edit = QLineEdit()
        self.api_key_edit.setPlaceholderText("未接入后端，请勿输入API密钥")
        self.api_key_edit.setEchoMode(QLineEdit.Password)
        self.api_key_edit.setEnabled(False)  # 凭据死控件禁用:无后端不收集凭据
        server_layout.addRow("API密钥（未接入）:", self.api_key_edit)

        self.api_version_combo = QComboBox()
        self.api_version_combo.addItems(["v1", "v2", "v3"])
        self.api_version_combo.setCurrentText("v2")
        server_layout.addRow("API版本:", self.api_version_combo)

        self.timeout_spin = QSpinBox()
        self.timeout_spin.setRange(5, 300)
        self.timeout_spin.setValue(30)
        self.timeout_spin.setSuffix("秒")
        server_layout.addRow("超时时间:", self.timeout_spin)

        layout.addWidget(server_group)

        # 认证配置
        auth_group = QGroupBox("认证配置")
        auth_layout = QFormLayout(auth_group)

        self.auth_type_combo = QComboBox()
        self.auth_type_combo.addItems(["API Key", "OAuth 2.0", "JWT Token"])
        auth_layout.addRow("认证类型:", self.auth_type_combo)

        self.username_edit = QLineEdit()
        self.username_edit.setPlaceholderText("未接入后端，请勿输入用户名")
        self.username_edit.setEnabled(False)
        auth_layout.addRow("用户名（未接入）:", self.username_edit)

        self.password_edit = QLineEdit()
        self.password_edit.setPlaceholderText("未接入后端，请勿输入密码")
        self.password_edit.setEchoMode(QLineEdit.Password)
        self.password_edit.setEnabled(False)  # 凭据死控件禁用
        auth_layout.addRow("密码（未接入）:", self.password_edit)

        layout.addWidget(auth_group)

        # 高级设置
        advanced_group = QGroupBox("高级设置")
        advanced_layout = QFormLayout(advanced_group)

        self.retry_count_spin = QSpinBox()
        self.retry_count_spin.setRange(1, 10)
        self.retry_count_spin.setValue(3)
        advanced_layout.addRow("重试次数:", self.retry_count_spin)

        self.rate_limit_spin = QSpinBox()
        self.rate_limit_spin.setRange(1, 1000)
        self.rate_limit_spin.setValue(100)
        self.rate_limit_spin.setSuffix("请求/分钟")
        advanced_layout.addRow("速率限制:", self.rate_limit_spin)

        self.enable_cache_check = QCheckBox("启用响应缓存（未接入）"); self.enable_cache_check.setEnabled(False)
        self.enable_cache_check.setChecked(True)
        advanced_layout.addRow(self.enable_cache_check)

        self.enable_compression_check = QCheckBox("启用数据压缩（未接入）"); self.enable_compression_check.setEnabled(False)
        self.enable_compression_check.setChecked(True)
        advanced_layout.addRow(self.enable_compression_check)

        layout.addWidget(advanced_group)

        return widget

    def create_register_tab(self):
        """创建节点注册选项卡"""
        widget = QFrame()
        layout = QVBoxLayout(widget)

        # 节点信息
        node_group = QGroupBox("本地节点信息")
        node_layout = QFormLayout(node_group)

        self.node_id_edit = QLineEdit()
        self.node_id_edit.setPlaceholderText("自动生成")
        node_layout.addRow("节点ID:", self.node_id_edit)

        self.node_name_edit = QLineEdit()
        self.node_name_edit.setPlaceholderText("我的交易节点")
        node_layout.addRow("节点名称:", self.node_name_edit)

        self.node_type_combo = QComboBox()
        self.node_type_combo.addItems(["分析节点", "数据节点", "交易节点", "监控节点"])
        node_layout.addRow("节点类型:", self.node_type_combo)

        self.node_region_combo = QComboBox()
        self.node_region_combo.addItems(["华东", "华北", "华南", "西南", "西北", "东北"])
        node_layout.addRow("节点区域:", self.node_region_combo)

        layout.addWidget(node_group)

        # 注册状态
        status_group = QGroupBox("注册状态")
        status_layout = QVBoxLayout(status_group)

        self.registration_status_label = QLabel("未注册")
        self.registration_status_label.setStyleSheet(
            "color: red; font-weight: bold;")
        status_layout.addWidget(self.registration_status_label)

        self.last_heartbeat_label = QLabel("从未")
        status_layout.addWidget(QLabel("最后心跳:"))
        status_layout.addWidget(self.last_heartbeat_label)

        # 注册按钮
        register_button_layout = QHBoxLayout()
        self.register_btn = QPushButton("注册节点")
        self.unregister_btn = QPushButton("注销节点")
        self.heartbeat_btn = QPushButton("发送心跳")

        self.register_btn.clicked.connect(self.register_node)
        self.unregister_btn.clicked.connect(self.unregister_node)
        self.heartbeat_btn.clicked.connect(self.send_heartbeat)

        register_button_layout.addWidget(self.register_btn)
        register_button_layout.addWidget(self.unregister_btn)
        register_button_layout.addWidget(self.heartbeat_btn)
        status_layout.addLayout(register_button_layout)

        layout.addWidget(status_group)

        # 已注册节点列表
        registered_group = QGroupBox("已注册节点")
        registered_layout = QVBoxLayout(registered_group)

        self.registered_nodes_table = QTableWidget()
        self.registered_nodes_table.setColumnCount(6)
        self.registered_nodes_table.setHorizontalHeaderLabels([
            "节点ID", "节点名称", "类型", "区域", "状态", "最后心跳"
        ])
        self.registered_nodes_table.horizontalHeader().setStretchLastSection(True)
        registered_layout.addWidget(self.registered_nodes_table)

        layout.addWidget(registered_group)

        return widget

    def create_sync_tab(self):
        """创建任务同步选项卡"""
        widget = QFrame()
        layout = QVBoxLayout(widget)

        # 同步设置
        sync_settings_group = QGroupBox("同步设置")
        sync_settings_layout = QFormLayout(sync_settings_group)

        self.sync_interval_spin = QSpinBox()
        self.sync_interval_spin.setRange(1, 3600)
        self.sync_interval_spin.setValue(60)
        self.sync_interval_spin.setSuffix("秒")
        sync_settings_layout.addRow("同步间隔:", self.sync_interval_spin)

        self.sync_data_types = QListWidget()
        self.sync_data_types.setMaximumHeight(120)
        sync_data_items = [
            "股票数据", "技术指标", "策略结果", "回测报告", "用户配置", "日志文件"
        ]
        for item_text in sync_data_items:
            item = QListWidgetItem(item_text)
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked)
            self.sync_data_types.addItem(item)
        sync_settings_layout.addRow("同步数据类型:", self.sync_data_types)

        self.auto_sync_check = QCheckBox("启用自动同步（未接入）"); self.auto_sync_check.setEnabled(False)
        self.auto_sync_check.setChecked(True)
        sync_settings_layout.addRow(self.auto_sync_check)

        layout.addWidget(sync_settings_group)

        # 同步状态
        sync_status_group = QGroupBox("同步状态")
        sync_status_layout = QVBoxLayout(sync_status_group)

        # 进度条
        self.sync_progress = QProgressBar()
        sync_status_layout.addWidget(QLabel("同步进度:"))
        sync_status_layout.addWidget(self.sync_progress)

        # 状态信息
        status_info_layout = QFormLayout()
        self.last_sync_label = QLabel("从未")
        self.sync_count_label = QLabel("未接入")
        self.sync_errors_label = QLabel("未接入")

        status_info_layout.addRow("最后同步:", self.last_sync_label)
        status_info_layout.addRow("同步次数:", self.sync_count_label)
        status_info_layout.addRow("同步错误:", self.sync_errors_label)

        sync_status_layout.addLayout(status_info_layout)

        layout.addWidget(sync_status_group)

        # 同步任务列表
        tasks_group = QGroupBox("同步任务")
        tasks_layout = QVBoxLayout(tasks_group)

        self.sync_tasks_table = QTableWidget()
        self.sync_tasks_table.setColumnCount(5)
        self.sync_tasks_table.setHorizontalHeaderLabels([
            "任务ID", "数据类型", "状态", "进度", "最后更新"
        ])
        self.sync_tasks_table.horizontalHeader().setStretchLastSection(True)
        tasks_layout.addWidget(self.sync_tasks_table)

        # 任务操作按钮
        task_button_layout = QHBoxLayout()
        self.manual_sync_btn = QPushButton("手动同步")
        self.clear_tasks_btn = QPushButton("清空任务")
        self.retry_failed_btn = QPushButton("重试失败")

        self.manual_sync_btn.clicked.connect(self.manual_sync)
        self.clear_tasks_btn.clicked.connect(self.clear_tasks)
        self.retry_failed_btn.clicked.connect(self.retry_failed_tasks)

        task_button_layout.addWidget(self.manual_sync_btn)
        task_button_layout.addWidget(self.clear_tasks_btn)
        task_button_layout.addWidget(self.retry_failed_btn)
        tasks_layout.addLayout(task_button_layout)

        layout.addWidget(tasks_group)

        return widget

    def create_monitor_tab(self):
        """创建监控面板选项卡"""
        widget = QFrame()
        layout = QVBoxLayout(widget)

        # API统计
        api_stats_group = QGroupBox("API统计")
        api_stats_layout = QFormLayout(api_stats_group)

        self.total_requests_label = QLabel("未接入")
        self.successful_requests_label = QLabel("未接入")
        self.failed_requests_label = QLabel("未接入")
        self.avg_response_time_label = QLabel("未接入")

        api_stats_layout.addRow("总请求数:", self.total_requests_label)
        api_stats_layout.addRow("成功请求:", self.successful_requests_label)
        api_stats_layout.addRow("失败请求:", self.failed_requests_label)
        api_stats_layout.addRow("平均响应时间:", self.avg_response_time_label)

        layout.addWidget(api_stats_group)

        # 实时监控
        realtime_group = QGroupBox("实时监控")
        realtime_layout = QVBoxLayout(realtime_group)

        self.monitor_log = QTextEdit()
        self.monitor_log.document().setMaximumBlockCount(2000)
        self.monitor_log.setMaximumHeight(200)
        self.monitor_log.setReadOnly(True)
        realtime_layout.addWidget(self.monitor_log)

        # 监控控制
        monitor_control_layout = QHBoxLayout()
        self.start_monitor_btn = QPushButton("开始监控")
        self.stop_monitor_btn = QPushButton("停止监控")
        self.clear_log_btn = QPushButton("清空日志")

        self.start_monitor_btn.clicked.connect(self.start_monitoring)
        self.stop_monitor_btn.clicked.connect(self.stop_monitoring)
        self.clear_log_btn.clicked.connect(self.clear_monitor_log)

        monitor_control_layout.addWidget(self.start_monitor_btn)
        monitor_control_layout.addWidget(self.stop_monitor_btn)
        monitor_control_layout.addWidget(self.clear_log_btn)
        realtime_layout.addLayout(monitor_control_layout)

        layout.addWidget(realtime_group)

        # 错误日志
        error_group = QGroupBox("错误日志")
        error_layout = QVBoxLayout(error_group)

        self.error_table = QTableWidget()
        self.error_table.setColumnCount(4)
        self.error_table.setHorizontalHeaderLabels([
            "时间", "错误类型", "错误信息", "请求URL"
        ])
        self.error_table.horizontalHeader().setStretchLastSection(True)
        error_layout.addWidget(self.error_table)

        layout.addWidget(error_group)

        return widget

    def connect_signals(self):
        """连接信号"""
        self.api_connected.connect(self.on_api_connected)
        self.api_disconnected.connect(self.on_api_disconnected)
        self.task_completed.connect(self.on_task_completed)


    def load_default_configs(self):
        self.api_configs = {}
        if hasattr(self, 'node_id_edit'):
            self.node_id_edit.clear()
            self.node_id_edit.setPlaceholderText("未接入后端，无节点ID")


    def test_connection(self):
        QMessageBox.warning(self, "不可用", "云端API后端未接入，未执行连接测试。")


    def _on_connection_test_finished(self, success, message):
        self.test_connection_btn.setEnabled(False)
        self.test_connection_btn.setText("测试连接（未接入）")
        QMessageBox.warning(self, "不可用", "云端API后端未接入，未执行连接测试。")


    def start_sync(self):
        QMessageBox.warning(self, "不可用", "云端API后端未接入，未启动同步。")

    def stop_sync(self):
        """停止同步"""
        self.sync_timer.stop()

        self.start_sync_btn.setEnabled(True)
        self.stop_sync_btn.setEnabled(False)

        self.add_monitor_log("停止自动同步")


    def sync_data(self):
        self.sync_timer.stop()
        if hasattr(self, 'add_monitor_log'):
            self.add_monitor_log("云端同步未接入，未同步任何数据")

    def add_sync_task(self, task_id, data_type, status, progress):
        """添加同步任务"""
        row = self.sync_tasks_table.rowCount()
        self.sync_tasks_table.insertRow(row)

        self.sync_tasks_table.setItem(row, 0, QTableWidgetItem(task_id))
        self.sync_tasks_table.setItem(row, 1, QTableWidgetItem(data_type))
        self.sync_tasks_table.setItem(row, 2, QTableWidgetItem(status))
        self.sync_tasks_table.setItem(row, 3, QTableWidgetItem(f"{progress}%"))
        self.sync_tasks_table.setItem(
            row, 4, QTableWidgetItem(time.strftime("%H:%M:%S")))


    def register_node(self):
        QMessageBox.warning(self, "不可用", "云端API后端未接入，未注册节点。")


    def unregister_node(self):
        QMessageBox.warning(self, "不可用", "云端API后端未接入，未注销节点。")


    def send_heartbeat(self):
        QMessageBox.warning(self, "不可用", "云端API后端未接入，未发送心跳。")


    def manual_sync(self):
        QMessageBox.warning(self, "不可用", "云端API后端未接入，未执行同步。")

    def clear_tasks(self):
        """清空任务"""
        self.sync_tasks_table.setRowCount(0)
        self.add_monitor_log("清空同步任务")


    def retry_failed_tasks(self):
        QMessageBox.warning(self, "不可用", "云端API后端未接入，未重试任务。")


    def start_monitoring(self):
        QMessageBox.warning(self, "不可用", "云端API后端未接入，未开始监控。")

    def stop_monitoring(self):
        """停止监控"""
        self.add_monitor_log("停止API监控")

    def clear_monitor_log(self):
        """清空监控日志"""
        self.monitor_log.clear()

    def add_monitor_log(self, message):
        """添加监控日志"""
        timestamp = time.strftime("%H:%M:%S")
        log_message = f"[{timestamp}] {message}"
        self.monitor_log.append(log_message)

        # 自动滚动到底部
        scrollbar = self.monitor_log.verticalScrollBar()
        scrollbar.setValue(scrollbar.maximum())

    def on_api_connected(self, url):
        """处理API连接"""
        self.add_monitor_log(f"API连接事件（未接入后端，不代表已连接）: {url}")

    def on_api_disconnected(self, url):
        """处理API断开"""
        self.add_monitor_log(f"API连接断开: {url}")

    def on_task_completed(self, task_data):
        """处理任务完成"""
        self.add_monitor_log(f"任务完成: {task_data.get('task_id', 'unknown')}")

    def closeEvent(self, event):
        """关闭事件"""
        # 停止同步定时器
        if self.sync_timer.isActive():
            self.sync_timer.stop()
        super().closeEvent(event)
        event.accept()
