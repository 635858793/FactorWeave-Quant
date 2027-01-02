"""
告警规则编辑对话框

提供完整的告警规则新增和编辑功能
"""

from loguru import logger
from typing import Dict, Optional
from PyQt5.QtWidgets import (
    QVBoxLayout, QHBoxLayout, QFormLayout, QGroupBox,
    QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox, QCheckBox,
    QPushButton, QTextEdit, QLabel, QDialogButtonBox, QMessageBox,
    QTabWidget, QWidget, QSlider, QFrame
)
from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtGui import QFont

from .base_dialog import BaseDialog
from core.utils.user_error import show_user_error

logger = logger


class AlertRuleDialog(BaseDialog):
    """告警规则编辑对话框"""

    rule_saved = pyqtSignal(dict)  # 规则保存信号

    def __init__(self, parent=None, rule_data: Optional[Dict] = None):
        self.rule_data = rule_data or {}
        self.is_edit_mode = bool(rule_data)

        title = "编辑告警规则" if self.is_edit_mode else "新增告警规则"
        
        super().__init__(
            parent,
            title=title,
            size=(600, 500),
            settings_key="AlertRuleDialog"
        )

        self.init_ui()
        self.load_rule_data()

    def init_ui(self):
        """初始化UI"""
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(10)

        # 创建标签页
        self.tab_widget = QTabWidget()

        # 基本信息标签页
        self.basic_tab = self.create_basic_tab()
        self.tab_widget.addTab(self.basic_tab, "基本信息")

        # 条件设置标签页
        self.condition_tab = self.create_condition_tab()
        self.tab_widget.addTab(self.condition_tab, "触发条件")

        # 通知设置标签页
        self.notification_tab = self.create_notification_tab()
        self.tab_widget.addTab(self.notification_tab, "通知设置")

        layout.addWidget(self.tab_widget)

        # 按钮区域
        button_box = QDialogButtonBox(
            QDialogButtonBox.Ok | QDialogButtonBox.Cancel,
            Qt.Horizontal
        )
        button_box.accepted.connect(self.accept_rule)
        button_box.rejected.connect(self.reject)

        # 添加测试按钮
        self.test_button = QPushButton("测试规则")
        self.test_button.clicked.connect(self.test_rule)
        button_box.addButton(self.test_button, QDialogButtonBox.ActionRole)

        layout.addWidget(button_box)

    def create_basic_tab(self) -> QWidget:
        """创建基本信息标签页"""
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(10)

        # 基本信息组
        basic_group = QGroupBox("规则基本信息")
        basic_layout = QFormLayout()

        # 规则名称
        self.rule_name = QLineEdit()
        self.rule_name.setPlaceholderText("输入规则名称")
        basic_layout.addRow("规则名称*:", self.rule_name)

        # 规则类型
        self.rule_type = QComboBox()
        self.rule_type.addItems([
            "系统资源", "业务逻辑", "系统健康", "性能指标",
            "数据质量", "安全事件", "自定义"
        ])
        basic_layout.addRow("规则类型:", self.rule_type)

        # 优先级
        self.priority = QComboBox()
        self.priority.addItems(["低", "中", "高", "紧急"])
        self.priority.setCurrentText("中")
        basic_layout.addRow("优先级:", self.priority)

        # 规则状态
        self.enabled = QCheckBox("启用此规则")
        self.enabled.setChecked(True)
        basic_layout.addRow("", self.enabled)

        # 规则描述
        self.description = QTextEdit()
        self.description.setMaximumHeight(80)
        self.description.setPlaceholderText("输入规则描述...")
        basic_layout.addRow("规则描述:", self.description)

        basic_group.setLayout(basic_layout)
        layout.addWidget(basic_group)

        # 分类标签
        tags_group = QGroupBox("分类标签")
        tags_layout = QFormLayout()

        self.tags = QLineEdit()
        self.tags.setPlaceholderText("多个标签用逗号分隔，如：CPU,内存,性能")
        tags_layout.addRow("标签:", self.tags)

        tags_group.setLayout(tags_layout)
        layout.addWidget(tags_group)

        layout.addStretch()
        return tab

    def create_condition_tab(self) -> QWidget:
        """创建条件设置标签页"""
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(10)

        # 监控指标组
        metric_group = QGroupBox("监控指标")
        metric_layout = QFormLayout()

        # 指标类型
        self.metric_type = QComboBox()
        self.metric_type.addItems([
            "CPU使用率", "内存使用率", "磁盘使用率", "网络流量",
            "响应时间", "错误率", "吞吐量", "连接数", "自定义指标"
        ])
        self.metric_type.currentTextChanged.connect(self.on_metric_type_changed)
        metric_layout.addRow("监控指标:", self.metric_type)

        # 比较操作符
        self.operator = QComboBox()
        self.operator.addItems([">", ">=", "<", "<=", "==", "!="])
        metric_layout.addRow("比较操作:", self.operator)

        # 阈值设置
        threshold_layout = QHBoxLayout()
        self.threshold_value = QDoubleSpinBox()
        self.threshold_value.setRange(0, 999999)
        self.threshold_value.setDecimals(2)
        threshold_layout.addWidget(self.threshold_value)

        self.threshold_unit = QComboBox()
        self.threshold_unit.addItems(["%", "MB", "GB", "ms", "s", "次/秒", "个"])
        threshold_layout.addWidget(self.threshold_unit)

        metric_layout.addRow("阈值:", threshold_layout)

        # 持续时间
        self.duration = QSpinBox()
        self.duration.setRange(1, 3600)
        self.duration.setValue(60)
        self.duration.setSuffix("秒")
        metric_layout.addRow("持续时间:", self.duration)

        metric_group.setLayout(metric_layout)
        layout.addWidget(metric_group)

        # 高级条件组
        advanced_group = QGroupBox("高级条件")
        advanced_layout = QFormLayout()

        # 检查频率
        self.check_interval = QSpinBox()
        self.check_interval.setRange(10, 3600)
        self.check_interval.setValue(60)
        self.check_interval.setSuffix("秒")
        advanced_layout.addRow("检查频率:", self.check_interval)

        # 静默期
        self.silence_period = QSpinBox()
        self.silence_period.setRange(0, 86400)
        self.silence_period.setValue(300)
        self.silence_period.setSuffix("秒")
        advanced_layout.addRow("静默期:", self.silence_period)

        # 最大告警次数
        self.max_alerts = QSpinBox()
        self.max_alerts.setRange(1, 100)
        self.max_alerts.setValue(10)
        advanced_layout.addRow("最大告警次数:", self.max_alerts)

        advanced_group.setLayout(advanced_layout)
        layout.addWidget(advanced_group)

        layout.addStretch()
        return tab

    def create_notification_tab(self) -> QWidget:
        """创建通知设置标签页"""
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(10)

        # 通知方式组
        method_group = QGroupBox("通知方式")
        method_layout = QFormLayout()

        self.email_notify = QCheckBox("邮件通知")
        self.email_notify.setChecked(True)
        method_layout.addRow("", self.email_notify)

        self.sms_notify = QCheckBox("短信通知")
        method_layout.addRow("", self.sms_notify)

        self.webhook_notify = QCheckBox("Webhook通知")
        method_layout.addRow("", self.webhook_notify)

        self.dingtalk_notify = QCheckBox("钉钉通知")
        method_layout.addRow("", self.dingtalk_notify)

        self.desktop_notify = QCheckBox("桌面通知")
        self.desktop_notify.setChecked(True)
        method_layout.addRow("", self.desktop_notify)

        self.sound_notify = QCheckBox("声音提醒")
        method_layout.addRow("", self.sound_notify)

        method_group.setLayout(method_layout)
        layout.addWidget(method_group)

        # 收件人设置组
        recipients_group = QGroupBox("收件人设置")
        recipients_layout = QFormLayout()

        self.email_recipients = QLineEdit()
        self.email_recipients.setPlaceholderText("多个邮箱用逗号分隔")
        recipients_layout.addRow("邮件收件人:", self.email_recipients)

        self.sms_recipients = QLineEdit()
        self.sms_recipients.setPlaceholderText("多个手机号用逗号分隔")
        recipients_layout.addRow("短信收件人:", self.sms_recipients)

        self.webhook_url = QLineEdit()
        self.webhook_url.setPlaceholderText("Webhook URL")
        recipients_layout.addRow("Webhook URL:", self.webhook_url)

        self.dingtalk_webhook_url = QLineEdit()
        self.dingtalk_webhook_url.setPlaceholderText("钉钉Webhook URL")
        recipients_layout.addRow("钉钉Webhook URL:", self.dingtalk_webhook_url)

        recipients_group.setLayout(recipients_layout)
        layout.addWidget(recipients_group)

        # 消息模板组
        template_group = QGroupBox("消息模板")
        template_layout = QFormLayout()

        self.message_template = QTextEdit()
        self.message_template.setMaximumHeight(100)
        self.message_template.setPlaceholderText(
            "告警消息模板，支持变量：\n"
            "{rule_name} - 规则名称\n"
            "{metric_type} - 指标类型\n"
            "{current_value} - 当前值\n"
            "{threshold_value} - 阈值\n"
            "{timestamp} - 时间戳"
        )
        self.message_template.setText(
            "【FactorWeave-Quant】告警通知\n"
            "规则：{rule_name}\n"
            "指标：{metric_type}\n"
            "当前值：{current_value}\n"
            "阈值：{threshold_value}\n"
            "时间：{timestamp}"
        )
        template_layout.addRow("消息模板:", self.message_template)

        template_group.setLayout(template_layout)
        layout.addWidget(template_group)

        layout.addStretch()
        return tab

    def on_metric_type_changed(self, metric_type: str):
        """指标类型变化时更新单位"""
        unit_map = {
            "CPU使用率": "%",
            "内存使用率": "%",
            "磁盘使用率": "%",
            "网络流量": "MB",
            "响应时间": "ms",
            "错误率": "%",
            "吞吐量": "次/秒",
            "连接数": "个"
        }

        unit = unit_map.get(metric_type, "%")
        index = self.threshold_unit.findText(unit)
        if index >= 0:
            self.threshold_unit.setCurrentIndex(index)

    def load_rule_data(self):
        """加载规则数据"""
        if not self.rule_data:
            return
        self._config_fill_errors = []

        try:
            # 基本信息
            self.rule_name.setText(self.rule_data.get('name', ''))
            self.rule_type.setCurrentText(self.rule_data.get('rule_type', self.rule_data.get('type', '系统资源')))
            self.priority.setCurrentText(self.rule_data.get('priority', '中'))
            self.enabled.setChecked((self.rule_data.get('enabled') is True or (isinstance(self.rule_data.get('enabled'),(int,float)) and not isinstance(self.rule_data.get('enabled'),bool) and self.rule_data.get('enabled')==1) or (isinstance(self.rule_data.get('enabled'),str) and self.rule_data.get('enabled').strip().lower() in ('true','1'))))
            self.description.setText(self.rule_data.get('description', ''))
            self.tags.setText(self.rule_data.get('tags', ''))

            # 条件设置
            if 'conditions' in self.rule_data:
                conditions = self.rule_data.get('conditions', {})
                self.metric_type.setCurrentText(conditions.get('metric_type', conditions.get('metric_name', 'CPU使用率')))
                self.operator.setCurrentText(conditions.get('operator', '>'))
                self._config_fill_errors = getattr(self, '_config_fill_errors', []) + __import__('gui.config_fill', fromlist=['fill_spin_fields']).fill_spin_fields([('threshold_value', self.threshold_value, conditions, 'threshold_value')])
                self.threshold_unit.setCurrentText(conditions.get('threshold_unit', '%'))
                self._config_fill_errors = getattr(self, '_config_fill_errors', []) + __import__('gui.config_fill', fromlist=['fill_spin_fields']).fill_spin_fields([('duration', self.duration, conditions, 'duration')])
                self._config_fill_errors = getattr(self, '_config_fill_errors', []) + __import__('gui.config_fill', fromlist=['fill_spin_fields']).fill_spin_fields([('check_interval', self.check_interval, conditions, 'check_interval')])
                self._config_fill_errors = getattr(self, '_config_fill_errors', []) + __import__('gui.config_fill', fromlist=['fill_spin_fields']).fill_spin_fields([('silence_period', self.silence_period, conditions, 'silence_period')])
                self._config_fill_errors = getattr(self, '_config_fill_errors', []) + __import__('gui.config_fill', fromlist=['fill_spin_fields']).fill_spin_fields([('max_alerts', self.max_alerts, conditions, 'max_alerts')])
            else:
                # 直接从扁平结构加载
                self.metric_type.setCurrentText(self.rule_data.get('metric_name', 'CPU使用率'))
                self.operator.setCurrentText(self.rule_data.get('operator', '>'))
                self._config_fill_errors = getattr(self, '_config_fill_errors', []) + __import__('gui.config_fill', fromlist=['fill_spin_fields']).fill_spin_fields([('threshold_value', self.threshold_value, self.rule_data, 'threshold_value')])
                self.threshold_unit.setCurrentText(self.rule_data.get('threshold_unit', '%'))
                self._config_fill_errors = getattr(self, '_config_fill_errors', []) + __import__('gui.config_fill', fromlist=['fill_spin_fields']).fill_spin_fields([('duration', self.duration, self.rule_data, 'duration')])
                self._config_fill_errors = getattr(self, '_config_fill_errors', []) + __import__('gui.config_fill', fromlist=['fill_spin_fields']).fill_spin_fields([('check_interval', self.check_interval, self.rule_data, 'check_interval')])
                self._config_fill_errors = getattr(self, '_config_fill_errors', []) + __import__('gui.config_fill', fromlist=['fill_spin_fields']).fill_spin_fields([('silence_period', self.silence_period, self.rule_data, 'silence_period')])
                self._config_fill_errors = getattr(self, '_config_fill_errors', []) + __import__('gui.config_fill', fromlist=['fill_spin_fields']).fill_spin_fields([('max_alerts', self.max_alerts, self.rule_data, 'max_alerts')])

            # 通知设置
            if 'notifications' in self.rule_data:
                notifications = self.rule_data.get('notifications', {})
                self.email_notify.setChecked(__import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(notifications.get('email_notify', notifications.get('email_notification', True))))
                self.sms_notify.setChecked(__import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(notifications.get('sms_notify', notifications.get('sms_notification', False))))
                self.webhook_notify.setChecked(__import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(notifications.get('webhook_notify', notifications.get('webhook_notification', False))))
                self.dingtalk_notify.setChecked(__import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(notifications.get('dingtalk_notify', notifications.get('dingtalk_notification', False))))
                self.desktop_notify.setChecked(__import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(notifications.get('desktop_notify', notifications.get('desktop_notification', True))))
                self.sound_notify.setChecked(__import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(notifications.get('sound_notify', notifications.get('sound_notification', False))))
                self.email_recipients.setText(notifications.get('email_recipients', ''))
                self.sms_recipients.setText(notifications.get('sms_recipients', ''))
                self.webhook_url.setText(notifications.get('webhook_url', ''))
                self.dingtalk_webhook_url.setText(notifications.get('dingtalk_webhook_url', ''))
                self.message_template.setText(notifications.get('message_template', ''))
            else:
                # 直接从扁平结构加载
                self.email_notify.setChecked(__import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(self.rule_data.get('email_notification', True)))
                self.sms_notify.setChecked(__import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(self.rule_data.get('sms_notification', False)))
                self.webhook_notify.setChecked(__import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(self.rule_data.get('webhook_notification', False)))
                self.dingtalk_notify.setChecked(__import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(self.rule_data.get('dingtalk_notification', False)))
                self.desktop_notify.setChecked(__import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(self.rule_data.get('desktop_notification', True)))
                self.sound_notify.setChecked(__import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(self.rule_data.get('sound_notification', False)))
                self.email_recipients.setText(self.rule_data.get('email_recipients', ''))
                self.sms_recipients.setText(self.rule_data.get('sms_recipients', ''))
                self.webhook_url.setText(self.rule_data.get('webhook_url', ''))
                self.dingtalk_webhook_url.setText(self.rule_data.get('dingtalk_webhook_url', ''))
                self.message_template.setText(self.rule_data.get('message_template', ''))

        except Exception as e:
            logger.error(f"加载规则数据失败: {e}")

    def get_rule_data(self) -> Dict:
        """获取规则数据"""
        return {
            'id': self.rule_data.get('id'),
            'name': self.rule_name.text(),
            'rule_type': self.rule_type.currentText(),
            'type': self.rule_type.currentText(),  # 兼容性字段
            'priority': self.priority.currentText(),
            'enabled': self.enabled.isChecked(),
            'description': self.description.toPlainText(),
            'tags': self.tags.text(),
            'metric_name': self.metric_type.currentText(),
            'operator': self.operator.currentText(),
            'threshold_value': self.threshold_value.value(),
            'threshold_unit': self.threshold_unit.currentText(),
            'duration': self.duration.value(),
            'check_interval': self.check_interval.value(),
            'silence_period': self.silence_period.value(),
            'max_alerts': self.max_alerts.value(),
            'email_notification': self.email_notify.isChecked(),
            'sms_notification': self.sms_notify.isChecked(),
            'webhook_notification': self.webhook_notify.isChecked(),
            'dingtalk_notification': self.dingtalk_notify.isChecked(),
            'desktop_notification': self.desktop_notify.isChecked(),
            'sound_notification': self.sound_notify.isChecked(),
            'message_template': self.message_template.toPlainText(),
            'email_recipients': self.email_recipients.text(),
            'sms_recipients': self.sms_recipients.text(),
            'webhook_url': self.webhook_url.text(),
            'dingtalk_webhook_url': self.dingtalk_webhook_url.text(),
            'conditions': {
                'metric_type': self.metric_type.currentText(),
                'metric_name': self.metric_type.currentText(),
                'operator': self.operator.currentText(),
                'threshold_value': self.threshold_value.value(),
                'threshold_unit': self.threshold_unit.currentText(),
                'duration': self.duration.value(),
                'check_interval': self.check_interval.value(),
                'silence_period': self.silence_period.value(),
                'max_alerts': self.max_alerts.value()
            },
            'notifications': {
                'email_notify': self.email_notify.isChecked(),
                'email_notification': self.email_notify.isChecked(),
                'sms_notify': self.sms_notify.isChecked(),
                'sms_notification': self.sms_notify.isChecked(),
                'webhook_notify': self.webhook_notify.isChecked(),
                'webhook_notification': self.webhook_notify.isChecked(),
                'dingtalk_notify': self.dingtalk_notify.isChecked(),
                'dingtalk_notification': self.dingtalk_notify.isChecked(),
                'desktop_notify': self.desktop_notify.isChecked(),
                'desktop_notification': self.desktop_notify.isChecked(),
                'sound_notify': self.sound_notify.isChecked(),
                'sound_notification': self.sound_notify.isChecked(),
                'email_recipients': self.email_recipients.text(),
                'sms_recipients': self.sms_recipients.text(),
                'webhook_url': self.webhook_url.text(),
                'dingtalk_webhook_url': self.dingtalk_webhook_url.text(),
                'message_template': self.message_template.toPlainText()
            }
        }

    def validate_rule(self) -> bool:
        """验证规则数据"""
        if not self.rule_name.text().strip():
            QMessageBox.warning(self, "验证失败", "请输入规则名称")
            self.tab_widget.setCurrentIndex(0)
            self.rule_name.setFocus()
            return False

        if self.threshold_value.value() <= 0:
            QMessageBox.warning(self, "验证失败", "阈值必须大于0")
            self.tab_widget.setCurrentIndex(1)
            self.threshold_value.setFocus()
            return False

        if self.email_notify.isChecked() and not self.email_recipients.text().strip():
            QMessageBox.warning(self, "验证失败", "启用邮件通知时必须设置收件人")
            self.tab_widget.setCurrentIndex(2)
            self.email_recipients.setFocus()
            return False

        if self.sms_notify.isChecked() and not self.sms_recipients.text().strip():
            QMessageBox.warning(self, "验证失败", "启用短信通知时必须设置收件人")
            self.tab_widget.setCurrentIndex(2)
            self.sms_recipients.setFocus()
            return False

        if self.webhook_notify.isChecked() and not self.webhook_url.text().strip():
            QMessageBox.warning(self, "验证失败", "启用Webhook通知时必须设置URL")
            self.tab_widget.setCurrentIndex(2)
            self.webhook_url.setFocus()
            return False

        if self.dingtalk_notify.isChecked() and not self.dingtalk_webhook_url.text().strip():
            QMessageBox.warning(self, "验证失败", "启用钉钉通知时必须设置Webhook URL")
            self.tab_widget.setCurrentIndex(2)
            self.dingtalk_webhook_url.setFocus()
            return False

        return True

    def test_rule(self):
        """测试规则"""
        try:
            if not self.validate_rule():
                return

            rule_data = self.get_rule_data()

            # 模拟测试数据
            test_data = {
                'rule_name': rule_data['name'],
                'metric_type': rule_data['conditions']['metric_type'],
                'current_value': rule_data['conditions']['threshold_value'] + 10,
                'threshold_value': rule_data['conditions']['threshold_value'],
                'timestamp': '2024-01-15 10:30:00'
            }

            # 生成测试消息
            template = rule_data['notifications']['message_template']
            test_message = template.format(**test_data)

            QMessageBox.information(
                self, "规则测试",
                f"规则配置正确！\n\n模拟告警消息：\n{test_message}"
            )

        except Exception as e:
            show_user_error(self, "测试失败", e, context='规则测试失败:', level='critical')

    def accept_rule(self):
        """接受规则"""
        if getattr(self, '_config_fill_errors', None):
            QMessageBox.warning(self, "配置未完整加载",
                "以下字段非法/缺失,禁止保存以免默认值覆盖真实配置: "
                + ", ".join(self._config_fill_errors))
            return
        if self.validate_rule():
            rule_data = self.get_rule_data()
            self.rule_saved.emit(rule_data)
            self.accept()


class AlertRuleListWidget(QWidget):
    """告警规则列表组件（接 DB 持久化 + 引擎热加载）"""

    def __init__(self, parent=None, db_path=None):
        super().__init__(parent)
        self.db_path = db_path
        self.rules = []
        self.init_ui()
        self.load_rules()

    def init_ui(self):
        layout = QVBoxLayout(self)
        toolbar_layout = QHBoxLayout()
        self.add_rule_btn = QPushButton("新增规则")
        self.add_rule_btn.clicked.connect(self.add_rule)
        toolbar_layout.addWidget(self.add_rule_btn)
        self.edit_rule_btn = QPushButton("编辑规则")
        self.edit_rule_btn.clicked.connect(self.edit_rule)
        toolbar_layout.addWidget(self.edit_rule_btn)
        self.delete_rule_btn = QPushButton("删除规则")
        self.delete_rule_btn.clicked.connect(self.delete_rule)
        toolbar_layout.addWidget(self.delete_rule_btn)
        self.copy_rule_btn = QPushButton("复制规则")
        self.copy_rule_btn.clicked.connect(self.copy_rule)
        toolbar_layout.addWidget(self.copy_rule_btn)
        toolbar_layout.addStretch()
        layout.addLayout(toolbar_layout)
        from PyQt5.QtWidgets import QTreeWidget
        self.rules_tree = QTreeWidget()
        self.rules_tree.setHeaderLabels(["规则名称", "类型", "状态", "优先级", "阈值", "最后修改"])
        self.rules_tree.itemDoubleClicked.connect(self.edit_rule)
        layout.addWidget(self.rules_tree)

    def load_rules(self):
        """从 DB 回读规则填充列表"""
        from PyQt5.QtWidgets import QTreeWidgetItem
        from core.services.alert_rule_adapter import list_rule_dicts
        try:
            self.rules = list_rule_dicts(self.db_path)
        except Exception as e:
            show_user_error(self, "加载失败", e, context='告警规则加载失败(非真空):')
            return
        self.rules_tree.clear()
        for rule in self.rules:
            item = QTreeWidgetItem([
                rule.get('name', ''), rule.get('rule_type', ''),
                "启用" if __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(rule.get('enabled'),default=False) else "禁用",
                str(rule.get('priority', '')),
                f"{rule.get('threshold_value', '')}{rule.get('threshold_unit', '')}",
                str(rule.get('updated_at', ''))[:19],
            ])
            item.setData(0, Qt.UserRole, rule.get('id'))
            self.rules_tree.addTopLevelItem(item)

    def _selected_rule(self):
        item = self.rules_tree.currentItem()
        if not item:
            return None
        rule_id = item.data(0, Qt.UserRole)
        return next((r for r in self.rules if r.get('id') == rule_id), None)

    def add_rule(self):
        dialog = AlertRuleDialog(self)
        dialog.rule_saved.connect(self.on_rule_saved)
        dialog.exec_()

    def edit_rule(self):
        rule = self._selected_rule()
        if not rule:
            QMessageBox.information(self, "提示", "请选择要编辑的规则")
            return
        dialog = AlertRuleDialog(self, dict(rule))
        dialog.rule_saved.connect(self.on_rule_saved)
        dialog.exec_()

    def delete_rule(self):
        rule = self._selected_rule()
        if not rule:
            QMessageBox.information(self, "提示", "请选择要删除的规则")
            return
        reply = QMessageBox.question(
            self, "确认删除", f"确定要删除规则 '{rule.get('name')}' 吗？",
            QMessageBox.Yes | QMessageBox.No)
        if reply == QMessageBox.Yes:
            from core.services.alert_rule_adapter import delete_rule_status as _delete
            st = _delete(rule['id'], db_path=self.db_path)
            if st["deleted"] and st["applied"]:
                self.load_rules()
            elif st["deleted"]:
                self.load_rules()
                QMessageBox.warning(self, "已删除但未生效", "规则已从库中删除，但引擎热加载失败，旧规则可能继续触发，请重启或重试")
            else:
                QMessageBox.warning(self, "删除失败", "规则删除失败，请查看日志")

    def copy_rule(self):
        rule = self._selected_rule()
        if not rule:
            QMessageBox.information(self, "提示", "请选择要复制的规则")
            return
        copied = dict(rule)
        copied['id'] = None
        copied['name'] = f"{rule.get('name', '未命名规则')} - 副本"
        self.on_rule_saved(copied)

    def on_rule_saved(self, rule_data: Dict):
        """保存处理：落库 + 引擎热加载 + 列表回读"""
        from core.services.alert_rule_adapter import save_rule_dict_status
        st = save_rule_dict_status(rule_data, db_path=self.db_path)
        if not st["saved"]:
            QMessageBox.warning(self, "保存失败", "告警规则保存失败，请查看日志")
            return
        self.load_rules()
        if not st["applied"]:
            QMessageBox.warning(self, "已保存但未生效", "规则已落库，但引擎热加载失败，暂未生效，请重试保存或重启")
