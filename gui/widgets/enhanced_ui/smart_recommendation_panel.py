#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
智能推荐面板
提供基于用户行为分析的智能推荐功能
"""

import asyncio
import csv
import math
import traceback
from datetime import datetime, timedelta
from typing import Dict, Any, List, Optional, Tuple
from PyQt5.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QTableWidget, QTableWidgetItem,
    QFrame, QPushButton, QComboBox, QSlider, QTextEdit, QScrollArea,
    QGroupBox, QGridLayout, QProgressBar, QSplitter, QTabWidget,
    QListWidget, QListWidgetItem, QCheckBox, QSpinBox, QDialog, QMessageBox, QSizePolicy, QFileDialog
)
from PyQt5.QtCore import Qt, QTimer, pyqtSignal, QThread, pyqtSlot, QSize
from PyQt5.QtGui import QFont, QColor, QPalette, QPixmap, QIcon, QPainter, QMovie
import matplotlib.pyplot as plt
from matplotlib.backends.backend_qt5agg import FigureCanvasQTAgg as FigureCanvas
from matplotlib.figure import Figure
import pandas as pd
import numpy as np
from loguru import logger

from core.services.smart_recommendation_engine import SmartRecommendationEngine
from core.services.recommendation_model_trainer import RecommendationModelTrainer
from core.agents.bettafish_agent import BettaFishAgent
from core.services.bettafish_monitoring_service import BettaFishMonitoringService
from gui.widgets.enhanced_ui.hybrid_recommendation_workers import (
    HybridRecommendationWorker, CacheWarmupWorker, CacheClearWorker, CacheStatsWorker
)
try:
    from gui.widgets.bettafish_dashboard import BettaFishDashboard
except ImportError:
    BettaFishDashboard = None
from core.services.config_service import ConfigService
from core.utils.user_error import show_user_error


def _validate_api_address_port(address, port):
    """地址+端口校验,返回规范 base_url;非法抛 ValueError。"""
    from urllib.parse import urlparse
    if not isinstance(address, str) or not address.strip():
        raise ValueError('API地址不能为空')
    if not isinstance(port, str) or not port.strip().isdigit():
        raise ValueError('端口必须是1-65535之间的数字')
    _port = int(port.strip())
    if not (1 <= _port <= 65535):
        raise ValueError('端口必须是1-65535之间的数字')
    _addr = address.strip()
    if not _addr.startswith(('http://', 'https://')):
        _addr = f'http://{_addr}'
    _p = urlparse(_addr)
    if _p.scheme not in ('http', 'https') or not _p.hostname:
        raise ValueError(f'API地址非法: {address!r}')
    if _p.username or _p.password or _p.query or _p.fragment or _p.path not in ('', '/'):
        raise ValueError('API地址不得含userinfo/路径/query/fragment')
    try:
        _addr_port = _p.port
    except ValueError:
        raise ValueError('API地址端口非法')
    if _addr_port is not None and _addr_port != _port:
        raise ValueError(f'地址端口{_addr_port}与端口框{_port}冲突')
    _host = f'[{_p.hostname}]' if ':' in _p.hostname else _p.hostname
    return f'{_p.scheme}://{_host}:{_port}'


class SimpleConfigManager:
    """简单的配置管理器，作为ConfigService的后备方案"""
    
    def __init__(self):
        self._config_data = {}
    
    def get(self, key: str, default=None):
        """获取配置值"""
        try:
            keys = key.split('.')
            current = self._config_data
            for k in keys:
                if isinstance(current, dict) and k in current:
                    current = current[k]
                else:
                    return default
            return current
        except (AttributeError, TypeError, KeyError) as e:
            logger.warning(f"获取配置 {key} 失败: {e}")
            return default
    
    def set(self, key: str, value):
        """设置配置值"""
        try:
            keys = key.split('.')
            current = self._config_data
            for k in keys[:-1]:
                if k not in current:
                    current[k] = {}
                current = current[k]
            current[keys[-1]] = value
            logger.debug(f"配置已设置: {key} = {value}")
        except (AttributeError, TypeError, KeyError) as e:
            logger.error(f"设置配置 {key} 失败: {e}")


class RecommendationCard(QFrame):
    """推荐卡片组件"""

    # 信号定义
    card_clicked = pyqtSignal(dict)
    action_clicked = pyqtSignal(str, dict)

    def __init__(self, recommendation_data: Dict[str, Any], parent=None):
        super().__init__(parent)
        
        self.recommendation_data = recommendation_data
        self.setFrameStyle(QFrame.StyledPanel)
        # 修改：使用响应式布局
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        self.setMinimumHeight(105)
        self.setMaximumHeight(105)
        self.setCursor(Qt.PointingHandCursor)
        self.init_ui()
        self._apply_loaded_settings_to_controls()
        self._refresh_feedback_table()

    def init_ui(self):
        """初始化UI（精简版）"""
        layout = QVBoxLayout(self)
        # 修改：增加垂直空间确保内容完整显示
        layout.setContentsMargins(8, 6, 8, 8)
        layout.setSpacing(4)

        # 标题和评分
        header_layout = QHBoxLayout()

        # 修改：推荐标题字体从11降至10
        title = self.recommendation_data.get('title', '未知推荐')
        self.title_label = QLabel(title)
        self.title_label.setFont(QFont("Arial", 10, QFont.Bold))
        self.title_label.setWordWrap(True)
        self.title_label.setMaximumHeight(40)  # 限制标题高度
        header_layout.addWidget(self.title_label)

        header_layout.addStretch()

        # 修改：推荐评分字体从14降至11，尺寸从40x25降至35x22
        score = self.recommendation_data.get('score')
        self.score_label = QLabel(f"{score:.1f}" if isinstance(score,(int,float)) else "N/A")
        self.score_label.setFont(QFont("Arial", 11, QFont.Bold))
        self.score_label.setAlignment(Qt.AlignCenter)
        self.score_label.setMinimumSize(35, 22)
        self.score_label.setMaximumSize(35, 22)

        # 根据评分设置颜色
        if isinstance(score,(int,float)) and score >= 8.0:
            self.score_label.setStyleSheet("background-color: #27AE60; color: white; border-radius: 12px;")
        elif isinstance(score,(int,float)) and score >= 6.0:
            self.score_label.setStyleSheet("background-color: #F39C12; color: white; border-radius: 12px;")
        else:
            self.score_label.setStyleSheet("background-color: #E74C3C; color: white; border-radius: 12px;")

        header_layout.addWidget(self.score_label)

        layout.addLayout(header_layout)

        # 修改：推荐描述字体从9降至8，限制行数
        description = self.recommendation_data.get('description', '')
        # 限制描述长度
        if len(description) > 50:
            description = description[:47] + "..."
        self.description_label = QLabel(description)
        self.description_label.setFont(QFont("Arial", 8))
        self.description_label.setWordWrap(True)
        self.description_label.setStyleSheet("color: #7F8C8D;")
        self.description_label.setMaximumHeight(16)  # 限制描述高度
        layout.addWidget(self.description_label)

        # 标签和操作按钮
        footer_layout = QHBoxLayout()

        # 推荐类型标签
        rec_type = self.recommendation_data.get('type', 'unknown')
        type_colors = {
            'stock': '#3498DB',
            'strategy': '#9B59B6',
            'indicator': '#E67E22',
            'analysis': '#34495E'
        }

        self.type_label = QLabel(rec_type.upper())
        self.type_label.setFont(QFont("Arial", 8, QFont.Bold))
        self.type_label.setStyleSheet(f"""
            background-color: {type_colors.get(rec_type, '#95A5A6')};
            color: white;
            padding: 2px 6px;
            border-radius: 8px;
        """)
        footer_layout.addWidget(self.type_label)

        footer_layout.addStretch()

        # 修改：增大操作按钮尺寸和字体，确保可见性
        self.action_btn = QPushButton("详情")
        self.action_btn.setFont(QFont("Arial", 9, QFont.Bold))
        self.action_btn.setFixedSize(55, 22)
        self.action_btn.setStyleSheet("""
            QPushButton {
                background-color: #3498DB;
                color: white;
                border: none;
                padding: 3px 8px;
                border-radius: 10px;
            }
            QPushButton:hover {
                background-color: #2980B9;
            }
            QPushButton:pressed {
                background-color: #21618C;
            }
        """)
        self.action_btn.clicked.connect(self._on_action_clicked)
        footer_layout.addWidget(self.action_btn)

        layout.addLayout(footer_layout)

    def mousePressEvent(self, event):
        """鼠标点击事件"""
        if event.button() == Qt.LeftButton:
            self.card_clicked.emit(self.recommendation_data)
        super().mousePressEvent(event)

    def _on_action_clicked(self):
        """操作按钮点击"""
        self.action_clicked.emit("view_detail", self.recommendation_data)


class UserBehaviorChart(FigureCanvas):
    """用户行为分析图表"""

    def __init__(self, parent=None, width=8, height=6, dpi=100):
        self.fig = Figure(figsize=(width, height), dpi=dpi, facecolor='white')
        super().__init__(self.fig)
        self.setParent(parent)

        # 创建子图
        self.ax1 = self.fig.add_subplot(221)  # 使用频率
        self.ax2 = self.fig.add_subplot(222)  # 偏好分析
        self.ax3 = self.fig.add_subplot(223)  # 时间分布
        self.ax4 = self.fig.add_subplot(224)  # 推荐效果

        self.setup_charts()

    def setup_charts(self):
        """设置图表样式"""
        # 设置中文字体
        plt.rcParams['font.sans-serif'] = ['SimHei', 'Microsoft YaHei']
        plt.rcParams['axes.unicode_minus'] = False

        # 使用频率
        self.ax1.set_title('推荐统计', fontsize=10, fontweight='bold')
        self.ax1.set_ylabel('数量', fontsize=10, fontweight='bold')

        # 偏好分析
        self.ax2.set_title('数据规模', fontsize=10, fontweight='bold')

        # 时间分布
        self.ax3.set_title('使用时间分布', fontsize=10, fontweight='bold')
        self.ax3.set_xlabel('小时', fontsize=10, fontweight='bold')
        self.ax3.set_ylabel('活跃度', fontsize=10, fontweight='bold')

        # 推荐效果
        self.ax4.set_title('推荐效果统计', fontsize=10, fontweight='bold')

        self.fig.tight_layout()

    @staticmethod
    def _clean_metrics(value, upper=None):
        if not isinstance(value,dict): return {}
        out={}
        for k,v in value.items():
            if isinstance(v,bool) or not isinstance(v,(int,float)): continue
            v=float(v)
            if math.isfinite(v) and v>=0 and (upper is None or v<=upper): out[str(k)]=v
        return out
    @staticmethod
    def _show_no_data(ax,msg='暂无数据'):
        ax.text(.5,.5,msg,ha='center',va='center',transform=ax.transAxes,fontsize=10,color='#7F8C8D')
        ax.set_xticks([]); ax.set_yticks([])
    def update_behavior_data(self, behavior_data):
        """真实统计绘图；缺失维度显示暂无数据/未评估，不用演示常量。"""
        try:
            for ax in (self.ax1,self.ax2,self.ax3,self.ax4): ax.clear()
            self.setup_charts(); data=behavior_data if isinstance(behavior_data,dict) else {}
            usage=self._clean_metrics(data.get('usage_frequency'))
            if usage:
                bars=self.ax1.bar(list(usage),list(usage.values()),color='#3498DB',alpha=.8)
                self.ax1.tick_params(axis='both',rotation=30,labelsize=8)
                for bar,v in zip(bars,usage.values()):
                    self.ax1.text(bar.get_x()+bar.get_width()/2,bar.get_height(),f'{v:g}',ha='center',va='bottom',fontsize=8,fontweight='bold')
            else: self._show_no_data(self.ax1)
            scale={k:v for k,v in self._clean_metrics(data.get('preferences')).items() if v>0}
            if scale: self.ax2.pie(list(scale.values()),labels=list(scale),autopct='%1.1f%%',startangle=90)
            else: self._show_no_data(self.ax2)
            raw=data.get('time_distribution'); vals={}
            if isinstance(raw,dict):
                for h,v in raw.items():
                    try: h=int(h)
                    except (TypeError,ValueError): continue
                    c=self._clean_metrics({'v':v})
                    if 0<=h<=23 and 'v' in c: vals[h]=c['v']
            elif isinstance(raw,(list,tuple)) and len(raw)==24:
                for h,v in enumerate(raw):
                    c=self._clean_metrics({'v':v})
                    if 'v' in c: vals[h]=c['v']
            if len(vals)==24:
                act=[vals[h] for h in range(24)]; self.ax3.plot(range(24),act,'b-o',linewidth=1,markersize=4)
                self.ax3.fill_between(range(24),act,alpha=.3,color='#3498DB'); self.ax3.set_xlim(0,23); self.ax3.set_xticks(range(0,24,4))
            else: self._show_no_data(self.ax3,'暂无完整24小时数据')
            eff=self._clean_metrics(data.get('recommendation_effectiveness'),upper=1)
            if eff:
                bars=self.ax4.barh(list(eff),list(eff.values()),color='#27AE60')
                for bar,v in zip(bars,eff.values()):
                    self.ax4.text(v+.01,bar.get_y()+bar.get_height()/2,f'{v:.1%}',va='center',fontsize=8,fontweight='bold')
                self.ax4.set_xlim(0,1)
            else: self._show_no_data(self.ax4,'未评估')
            self.fig.tight_layout(); self.draw(); return True
        except Exception as e:
            logger.error(f'更新用户行为图表失败: {e}'); return False


class SmartRecommendationPanel(QWidget):
    """
    智能推荐面板
    提供基于用户行为分析的个性化推荐功能
    """

    # 信号定义
    recommendation_selected = pyqtSignal(dict)     # 推荐选择信号
    feedback_submitted = pyqtSignal(str, dict)     # 反馈提交信号
    preferences_updated = pyqtSignal(dict)         # 偏好更新信号

    def __init__(self, parent=None, recommendation_engine: SmartRecommendationEngine = None,
                 model_trainer: RecommendationModelTrainer = None, bettafish_agent: BettaFishAgent = None,
                 monitoring_service: BettaFishMonitoringService = None):
        super().__init__(parent)

        self.recommendation_engine = recommendation_engine
        self.model_trainer = model_trainer
        
        # BettaFish相关组件
        self._bettafish_agent = bettafish_agent
        self._monitoring_service = monitoring_service

        # 配置服务
        self._config_service = None

        # 数据库服务（延迟初始化）
        self._database_service = None

        # 用户配置
        self.user_preferences = {}
        self.recommendation_history = []
        self.feedback_history = []

        # 当前资产类型
        self.current_asset_type = None

        # 加载持久化数据
        self._load_persistent_data()

        # 推荐配置
        self.max_recommendations = 10
        self.recommendation_types = ['stock', 'strategy', 'indicator']
        self.update_interval = 30  # 分钟

        # 定时器将在UI初始化后创建，避免QObject::startTimer警告
        self.update_timer = None

        self.init_ui()

        # 创建定时器（确保在主Qt线程中）
        self._create_update_timer()

        # 初始化事件订阅
        self._initialize_event_subscriptions()

        # 初始加载推荐
        self._load_initial_recommendations()

        logger.info("SmartRecommendationPanel 初始化完成")

    def init_ui(self):
        """初始化用户界面"""
        layout = QVBoxLayout(self)
        layout.setContentsMargins(5, 5, 5, 5)
        layout.setSpacing(5)

        # 控制面板
        control_panel = self._create_control_panel()
        layout.addWidget(control_panel)

        # 主要内容标签页
        main_tabs = QTabWidget(self)

        # 推荐内容标签页
        recommendations_tab = self._create_recommendations_tab()
        main_tabs.addTab(recommendations_tab, "智能推荐")

        # 用户画像标签页
        profile_tab = self._create_profile_tab()
        main_tabs.addTab(profile_tab, "👤 用户画像")

        # 推荐设置标签页
        settings_tab = self._create_settings_tab()
        main_tabs.addTab(settings_tab, "推荐设置")

        # 反馈管理标签页
        feedback_tab = self._create_feedback_tab()
        main_tabs.addTab(feedback_tab, "反馈管理")

        # BettaFish仪表板标签页
        bettafish_tab = self._create_bettafish_dashboard_tab()
        main_tabs.addTab(bettafish_tab, "🐠 BettaFish仪表板")
        layout.addWidget(main_tabs)


    def _create_control_panel(self) -> QWidget:
        """创建控制面板"""
        panel = QFrame(self)

        layout = QHBoxLayout(panel)

        # 推荐状态
        self.recommendation_status = QLabel("○ 推荐引擎状态未知/未检测")
        self.recommendation_status.setStyleSheet("color: green; font-weight: bold; font-size: 12px;")
        layout.addWidget(self.recommendation_status)

        # 推荐数量
        layout.addWidget(QLabel("推荐数量:"))
        self.recommendation_count_spin = QSpinBox()
        self.recommendation_count_spin.setRange(5, 20)
        self.recommendation_count_spin.setValue(self.max_recommendations)
        self.recommendation_count_spin.valueChanged.connect(self._on_count_changed)
        layout.addWidget(self.recommendation_count_spin)

        # 推荐类型过滤
        layout.addWidget(QLabel("类型过滤:"))
        self.type_filter_combo = QComboBox()
        self.type_filter_combo.addItems(["全部", "资产推荐", "策略推荐", "指标推荐", "分析推荐"])
        self.type_filter_combo.currentTextChanged.connect(self._filter_recommendations)
        layout.addWidget(self.type_filter_combo)

        # 更新频率
        layout.addWidget(QLabel("更新频率:"))
        self.update_frequency_combo = QComboBox()
        self.update_frequency_combo.addItems(["15分钟", "30分钟", "1小时", "2小时", "手动"])
        self.update_frequency_combo.setCurrentText("30分钟")
        self.update_frequency_combo.currentTextChanged.connect(self._on_frequency_changed)
        layout.addWidget(self.update_frequency_combo)

        layout.addStretch()

        # 刷新推荐按钮
        self.refresh_btn = QPushButton("刷新推荐")
        self.refresh_btn.clicked.connect(self._refresh_recommendations)
        layout.addWidget(self.refresh_btn)

        # 训练模型按钮
        self.train_model_btn = QPushButton("训练模型")
        self.train_model_btn.clicked.connect(self._train_recommendation_model)
        layout.addWidget(self.train_model_btn)

        return panel

    def _create_recommendations_tab(self) -> QWidget:
        """创建推荐内容标签页"""
        widget = QWidget()
        layout = QVBoxLayout(widget)

        # 推荐分类标签页
        rec_tabs = QTabWidget()

        # 混合推荐
        hybrid_tab = self._create_hybrid_recommendations_tab()
        rec_tabs.addTab(hybrid_tab, "混合推荐")

        # 股票推荐
        stock_tab = self._create_stock_recommendations_tab()
        rec_tabs.addTab(stock_tab, "资产推荐")

        # 策略推荐
        strategy_tab = self._create_strategy_recommendations_tab()
        rec_tabs.addTab(strategy_tab, "策略推荐")

        # 指标推荐
        indicator_tab = self._create_indicator_recommendations_tab()
        rec_tabs.addTab(indicator_tab, "指标推荐")

        layout.addWidget(rec_tabs)

        return widget

    def _create_hybrid_recommendations_tab(self) -> QWidget:
        """创建混合推荐标签页"""
        widget = QWidget()
        layout = QVBoxLayout(widget)

        # API配置面板
        api_config_panel = self._create_api_config_panel()
        layout.addWidget(api_config_panel)

        # 混合推荐控制面板
        control_panel = QFrame()
        control_layout = QHBoxLayout(control_panel)

        # 混合推荐参数设置
        layout.addWidget(control_panel)

        # 缓存管理按钮
        cache_buttons = QFrame()
        cache_layout = QHBoxLayout(cache_buttons)

        # 预热缓存按钮
        self.warm_cache_btn = QPushButton("预热缓存")
        self.warm_cache_btn.clicked.connect(self._warm_hybrid_cache)
        cache_layout.addWidget(self.warm_cache_btn)

        # 清空缓存按钮
        self.clear_cache_btn = QPushButton("清空缓存")
        self.clear_cache_btn.clicked.connect(self._clear_hybrid_cache)
        cache_layout.addWidget(self.clear_cache_btn)

        # 获取缓存统计按钮
        self.cache_stats_btn = QPushButton("缓存统计")
        self.cache_stats_btn.clicked.connect(self._get_cache_statistics)
        cache_layout.addWidget(self.cache_stats_btn)

        control_layout.addWidget(cache_buttons)

        # 推荐卡片滚动区域
        scroll_area = QScrollArea()
        scroll_area.setWidgetResizable(True)
        scroll_area.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)

        # 混合推荐卡片容器
        self.hybrid_cards_widget = QWidget()
        from PyQt5.QtWidgets import QGridLayout
        self.hybrid_cards_layout = QGridLayout(self.hybrid_cards_widget)
        self.hybrid_cards_layout.setSpacing(10)
        self.hybrid_cards_layout.setContentsMargins(5, 5, 5, 5)
        self.hybrid_cards_layout.setAlignment(Qt.AlignTop | Qt.AlignLeft)  # 卡片靠上靠左对齐

        scroll_area.setWidget(self.hybrid_cards_widget)
        layout.addWidget(scroll_area)

        # 加载混合推荐
        self._load_hybrid_recommendations()

        return widget

    def _create_api_config_panel(self) -> QWidget:
        """创建API配置面板（水平布局，单行显示）"""
        panel = QFrame()
        panel.setFrameStyle(QFrame.StyledPanel)
        
        # 水平布局，所有元素在同一行
        layout = QHBoxLayout(panel)
        layout.setContentsMargins(5, 10, 5, 10)
        layout.setSpacing(4)
        
        # 标题
        title_label = QLabel("🔧 API配置:")
        layout.addWidget(title_label)
        
        # API地址
        layout.addWidget(QLabel("地址:"))
        self.api_address_input = QTextEdit()
        self.api_address_input.setFixedHeight(30)
        self.api_address_input.setPlaceholderText("http://localhost")
        self.api_address_input.textChanged.connect(self._on_api_config_changed)
        layout.addWidget(self.api_address_input)
        
        # 端口
        layout.addWidget(QLabel("端口:"))
        self.api_port_input = QTextEdit()
        self.api_port_input.setFixedHeight(30)
        self.api_port_input.setPlaceholderText("8000")
        self.api_port_input.textChanged.connect(self._on_api_config_changed)
        layout.addWidget(self.api_port_input)
        
        # 连接测试
        self.test_connection_btn = QPushButton("测试")
        self.test_connection_btn.clicked.connect(self._test_api_connection)
        layout.addWidget(self.test_connection_btn)
        
        self.test_connection_status_label = QLabel("未测试")
        self.test_connection_status_label.setStyleSheet("color: #666; font-style: italic; font-size: 10px;")
        layout.addWidget(self.test_connection_status_label)
        
        # 保存按钮
        self.save_api_config_btn = QPushButton("保存")
        self.save_api_config_btn.clicked.connect(self._save_api_config)
        self.save_api_config_btn.setEnabled(False)  # 初始禁用，只有修改后才启用
        layout.addWidget(self.save_api_config_btn)
        
        layout.addStretch()  # 右侧弹性空间
        
        # 加载配置
        self._load_api_config()
        
        return panel

    def _load_api_config(self):
        """加载API配置"""
        try:
            # 从配置服务加载API地址和端口
            config_service = self._get_config_service()
            if config_service:
                api_url = config_service.get('hybrid_api.url', 'http://localhost:8000')
                api_port = config_service.get('hybrid_api.port', '8000')
                
                # 解析URL获取地址和端口
                if '://' in api_url:
                    address_part = api_url.split('://', 1)[1]
                    if ':' in address_part:
                        address, port = address_part.rsplit(':', 1)
                        self.api_address_input.setPlainText(f"http://{address}")
                        self.api_port_input.setPlainText(port)
                    else:
                        self.api_address_input.setPlainText(api_url)
                        self.api_port_input.setPlainText('8000')
                else:
                    self.api_address_input.setPlainText(api_url)
                    self.api_port_input.setPlainText(str(api_port))
                
                logger.info(f"API配置已加载: {api_url}")
            else:
                # 默认配置
                self.api_address_input.setPlainText("http://localhost")
                self.api_port_input.setPlainText("8000")
                logger.warning("配置服务不可用，使用默认API配置")
                
        except Exception as e:
            logger.error(f"加载API配置失败: {e}")
            # 加载失败时使用默认配置
            self.api_address_input.setPlainText("http://localhost")
            self.api_port_input.setPlainText("8000")

    def _save_api_config(self):
        """保存API配置"""
        try:
            api_address = self.api_address_input.toPlainText().strip()
            api_port = self.api_port_input.toPlainText().strip()
            
            # 验证输入
            if not api_address:
                QMessageBox.warning(self, "配置错误", "API地址不能为空")
                return
                
            if not api_port:
                QMessageBox.warning(self, "配置错误", "端口不能为空")
                return
                
            try:
                api_url = _validate_api_address_port(api_address, api_port)
            except ValueError as _ve:
                QMessageBox.warning(self, "配置错误", str(_ve))
                return
            
            # 保存到配置服务
            config_service = self._get_config_service()
            if config_service:
                saved = all([
                    config_service.set('hybrid_api.url', api_url),
                    config_service.set('hybrid_api.port', api_port),
                ])
                if not saved:
                    QMessageBox.warning(self, "保存失败", "API配置落盘失败，未保存")
                    return
                logger.info(f"API配置已保存: {api_url}")
                
                # 更新混合推荐worker的API地址
                try:
                    from gui.widgets.enhanced_ui.hybrid_recommendation_workers import update_api_base_url
                    update_api_base_url()
                    logger.info("混合推荐worker API地址已更新")
                except Exception as e:
                    logger.warning(f"更新worker API地址失败: {e}")
                
                # 显示成功消息
                QMessageBox.information(self, "保存成功", f"API配置已保存:\n地址: {api_address}\n端口: {api_port}")
                
                # 更新保存按钮状态
                self.save_api_config_btn.setEnabled(False)
            else:
                QMessageBox.warning(self, "保存失败", "配置服务不可用")
                
        except Exception as e:
            logger.error(f"保存API配置失败: {e}")
            show_user_error(self, "保存失败", e, context='保存配置时发生错误:', level='critical')

    def _test_api_connection(self):
        """测试API连接"""
        try:
            api_address = self.api_address_input.toPlainText().strip()
            api_port = self.api_port_input.toPlainText().strip()
            
            # 验证输入
            if not api_address or not api_port:
                self.test_connection_status_label.setText("请先输入完整配置")
                self.test_connection_status_label.setStyleSheet("color: #E74C3C; font-style: italic;")
                return
            
            try:
                _base = _validate_api_address_port(api_address, api_port)
            except ValueError as _ve:
                self.test_connection_status_label.setText(str(_ve))
                self.test_connection_status_label.setStyleSheet("color: #E74C3C; font-style: italic;")
                return
            test_url = f"{_base}/api/hybrid/status"
            
            # 禁用按钮并显示测试中
            self.test_connection_btn.setEnabled(False)
            self.test_connection_status_label.setText("测试中...")
            self.test_connection_status_label.setStyleSheet("color: #F39C12; font-style: italic;")
            
            # 在后台线程中测试连接
            from PyQt5.QtCore import QThread, pyqtSignal
            from PyQt5.QtWidgets import QApplication
            
            class ConnectionTestWorker(QThread):
                finished = pyqtSignal(bool, str)
                
                def __init__(self, test_url):
                    super().__init__()
                    self.test_url = test_url
                    
                def run(self):
                    try:
                        import requests
                        from plugins.http_response_cap import response_json_capped
                        response = requests.get(self.test_url, timeout=5,
                                                allow_redirects=False, stream=True)
                        if response.status_code != 200:
                            response.close()
                            self.finished.emit(False, f"连接失败: HTTP {response.status_code}")
                            return
                        _data = response_json_capped(response)
                        _st = str(_data.get('status', '')).strip().lower() if isinstance(_data, dict) else ''
                        if _st == 'available':
                            self.finished.emit(True, "连接成功(引擎可用)")
                        elif _st == 'initializing':
                            self.finished.emit(False, "服务可达但引擎初始化中")
                        else:
                            self.finished.emit(False, f"服务状态异常: {_st or '无status'}")
                    except requests.exceptions.ConnectionError:
                        self.finished.emit(False, "连接被拒绝，请检查服务是否启动")
                    except requests.exceptions.Timeout:
                        self.finished.emit(False, "连接超时，请检查网络")
                    except Exception as e:
                        self.finished.emit(False, f"连接错误: {str(e)}")
            
            # 创建并启动测试线程（保存引用，以便关闭时能停止线程）
            self._connection_test_worker = ConnectionTestWorker(test_url)
            self._connection_test_worker.finished.connect(self._on_connection_test_finished)
            self._connection_test_worker.start()
            
        except Exception as e:
            logger.error(f"启动连接测试失败: {e}")
            self.test_connection_status_label.setText("测试失败")
            self.test_connection_status_label.setStyleSheet("color: #E74C3C; font-style: italic;")
            self.test_connection_btn.setEnabled(True)

    def _on_connection_test_finished(self, success: bool, message: str):
        """连接测试完成处理"""
        # 恢复按钮状态
        self.test_connection_btn.setEnabled(True)
        
        # 显示测试结果
        if success:
            self.test_connection_status_label.setText("" + message)
            self.test_connection_status_label.setStyleSheet("color: #27AE60; font-weight: bold;")
        else:
            self.test_connection_status_label.setText("❌ " + message)
            self.test_connection_status_label.setStyleSheet("color: #E74C3C; font-weight: bold;")

    def _on_api_config_changed(self):
        """API配置变更处理"""
        # 检查是否有修改
        self.save_api_config_btn.setEnabled(True)

    def _get_config_service(self):
        """获取配置服务"""
        try:
            if hasattr(self, '_config_service') and self._config_service is not None:
                return self._config_service

            from core.containers import get_service_container
            container = get_service_container()
            self._config_service = container.resolve(ConfigService)
            logger.info("从服务容器获取配置服务成功")
            return self._config_service
        except Exception as e:
            logger.error(f"获取配置服务失败: {e}")
            return SimpleConfigManager()

    def _create_stock_recommendations_tab(self) -> QWidget:
        """创建股票推荐标签页"""
        widget = QWidget()
        layout = QVBoxLayout(widget)

        # 推荐卡片滚动区域
        scroll_area = QScrollArea()
        scroll_area.setWidgetResizable(True)
        scroll_area.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)

        # 修改：推荐卡片容器使用网格布局（一行4个，靠上对齐）
        self.stock_cards_widget = QWidget()
        from PyQt5.QtWidgets import QGridLayout
        self.stock_cards_layout = QGridLayout(self.stock_cards_widget)
        self.stock_cards_layout.setSpacing(10)
        self.stock_cards_layout.setContentsMargins(5, 5, 5, 5)
        self.stock_cards_layout.setAlignment(Qt.AlignTop | Qt.AlignLeft)  # 卡片靠上靠左对齐

        scroll_area.setWidget(self.stock_cards_widget)
        layout.addWidget(scroll_area)

        return widget

    def _create_strategy_recommendations_tab(self) -> QWidget:
        """创建策略推荐标签页"""
        widget = QWidget()
        layout = QVBoxLayout(widget)

        # 推荐卡片滚动区域
        scroll_area = QScrollArea()
        scroll_area.setWidgetResizable(True)

        # 修改：策略推荐也使用网格布局（一行4个，靠上对齐）
        self.strategy_cards_widget = QWidget()
        from PyQt5.QtWidgets import QGridLayout
        self.strategy_cards_layout = QGridLayout(self.strategy_cards_widget)
        self.strategy_cards_layout.setSpacing(10)
        self.strategy_cards_layout.setContentsMargins(5, 5, 5, 5)
        self.strategy_cards_layout.setAlignment(Qt.AlignTop | Qt.AlignLeft)  # 卡片靠上靠左对齐

        scroll_area.setWidget(self.strategy_cards_widget)
        layout.addWidget(scroll_area)

        return widget

    def _create_indicator_recommendations_tab(self) -> QWidget:
        """创建指标推荐标签页"""
        widget = QWidget()
        layout = QVBoxLayout(widget)

        # 推荐卡片滚动区域
        scroll_area = QScrollArea()
        scroll_area.setWidgetResizable(True)

        # 修改：指标推荐也使用网格布局（一行4个，靠上对齐）
        self.indicator_cards_widget = QWidget()
        from PyQt5.QtWidgets import QGridLayout
        self.indicator_cards_layout = QGridLayout(self.indicator_cards_widget)
        self.indicator_cards_layout.setSpacing(10)
        self.indicator_cards_layout.setContentsMargins(5, 5, 5, 5)
        self.indicator_cards_layout.setAlignment(Qt.AlignTop | Qt.AlignLeft)  # 卡片靠上靠左对齐

        scroll_area.setWidget(self.indicator_cards_widget)
        layout.addWidget(scroll_area)

        return widget

    def _create_profile_tab(self) -> QWidget:
        """创建用户画像标签页"""
        widget = QWidget()
        layout = QVBoxLayout(widget)

        # 分割器：用户信息和行为分析
        splitter = QSplitter(Qt.Horizontal)

        # 用户信息面板
        profile_group = QGroupBox("用户画像")
        profile_layout = QVBoxLayout(profile_group)

        # 基本信息
        basic_info_frame = QFrame()
        basic_info_layout = QGridLayout(basic_info_frame)

        self.profile_labels = {}
        profile_items = [
            ("用户类型", "user_type", "未建立画像"),
            ("经验水平", "experience_level", "未建立画像"),
            ("风险偏好", "risk_preference", "未建立画像"),
            ("投资风格", "investment_style", "未建立画像"),
            ("关注板块", "focus_sectors", "未建立画像"),
            ("使用时长", "usage_duration", "未建立画像"),
            ("活跃度", "activity_level", "未建立画像"),
            ("满意度", "satisfaction", "未建立画像")
        ]

        for i, (label, key, default_value) in enumerate(profile_items):
            row, col = i // 2, (i % 2) * 2
            basic_info_layout.addWidget(QLabel(f"{label}:"), row, col)

            value_label = QLabel(default_value)
            value_label.setStyleSheet("font-weight: bold; color: #2E86AB;")
            basic_info_layout.addWidget(value_label, row, col + 1)

            self.profile_labels[key] = value_label

        profile_layout.addWidget(basic_info_frame)

        # 偏好设置
        preferences_group = QGroupBox("偏好设置")
        preferences_layout = QGridLayout(preferences_group)

        self.preference_sliders = {}
        preference_items = [
            ("技术分析偏好", "technical_preference"),
            ("基本面分析偏好", "fundamental_preference"),
            ("量化策略偏好", "quantitative_preference"),
            ("风险管理偏好", "risk_management_preference")
        ]

        for i, (label, key) in enumerate(preference_items):
            preferences_layout.addWidget(QLabel(f"{label}:"), i, 0)

            slider = QSlider(Qt.Horizontal)
            slider.setRange(0, 100)
            slider.setValue(50)
            slider.valueChanged.connect(lambda v, k=key: self._on_preference_changed(k, v))
            preferences_layout.addWidget(slider, i, 1)

            value_label = QLabel("50%")
            preferences_layout.addWidget(value_label, i, 2)

            self.preference_sliders[key] = (slider, value_label)

        profile_layout.addWidget(preferences_group)

        splitter.addWidget(profile_group)

        # 行为分析图表
        behavior_group = QGroupBox("行为分析")
        behavior_layout = QVBoxLayout(behavior_group)

        self.behavior_chart = UserBehaviorChart()
        behavior_layout.addWidget(self.behavior_chart)

        splitter.addWidget(behavior_group)

        # 设置分割比例
        splitter.setSizes([300, 500])
        layout.addWidget(splitter)

        return widget

    def _create_settings_tab(self) -> QWidget:
        """创建推荐设置标签页"""
        widget = QWidget()
        layout = QVBoxLayout(widget)

        # 推荐算法设置
        algorithm_group = QGroupBox("推荐算法设置（未接入推荐引擎）")
        algorithm_layout = QGridLayout(algorithm_group)

        # 算法权重配置
        self.algorithm_weights = {}
        algorithm_items = [
            ("协同过滤权重", "collaborative_weight", 0.4),
            ("内容推荐权重", "content_weight", 0.3),
            ("行为分析权重", "behavior_weight", 0.2),
            ("热度推荐权重", "popularity_weight", 0.1)
        ]

        for i, (label, key, default_value) in enumerate(algorithm_items):
            algorithm_layout.addWidget(QLabel(f"{label}:"), i, 0)

            slider = QSlider(Qt.Horizontal)
            slider.setRange(0, 100)
            slider.setValue(int(default_value * 100)); slider.setEnabled(False)
            slider.setToolTip('未接入推荐引擎，暂不可调')
            slider.valueChanged.connect(lambda v, k=key: self._on_algorithm_weight_changed(k, v))
            algorithm_layout.addWidget(slider, i, 1)

            value_label = QLabel(f"{default_value:.1f}")
            algorithm_layout.addWidget(value_label, i, 2)

            self.algorithm_weights[key] = (slider, value_label)

        layout.addWidget(algorithm_group)

        # 推荐过滤设置
        filter_group = QGroupBox("推荐过滤设置")
        filter_layout = QGridLayout(filter_group)

        # 过滤选项
        self.filter_options = {}
        filter_items = [
            ("最低评分阈值（未接入）", "min_score_threshold", 0.0, False),
            ("相似度阈值", "similarity_threshold", 0.1, True),
            ("新鲜度权重（未接入）", "freshness_weight", 0.5, False),
            ("多样性权重（未接入）", "diversity_weight", 0.5, False)
        ]

        for i, (label, key, default_value, supported) in enumerate(filter_items):
            filter_layout.addWidget(QLabel(f"{label}:"), i, 0)
            slider = QSlider(Qt.Horizontal); slider.setRange(0, 100)
            slider.setValue(int(default_value*100)); slider.setEnabled(supported)
            if not supported: slider.setToolTip('未接入推荐引擎，暂不可调')
            slider.valueChanged.connect(lambda v,k=key:self._on_filter_changed(k,v))
            filter_layout.addWidget(slider, i, 1)
            value_label = QLabel(f"{default_value:.2f}")
            filter_layout.addWidget(value_label, i, 2)

            self.filter_options[key] = (slider, value_label)

        layout.addWidget(filter_group)

        # 个性化设置
        personalization_group = QGroupBox("个性化设置（未接入推荐引擎）")
        personalization_layout = QVBoxLayout(personalization_group)

        # 个性化选项
        self.personalization_options = {}
        personalization_items = [
            ("启用个性化推荐", "enable_personalization"),
            ("学习用户偏好", "learn_preferences"),
            ("考虑历史行为", "consider_history"),
            ("实时调整推荐", "realtime_adjustment"),
            ("跨设备同步", "cross_device_sync")
        ]

        for label, key in personalization_items:
            checkbox = QCheckBox(label); checkbox.setChecked(True); checkbox.setEnabled(False)
            checkbox.setToolTip('未接入推荐引擎，暂不可调')
            checkbox.toggled.connect(lambda checked, k=key: self._on_personalization_changed(k, checked))
            personalization_layout.addWidget(checkbox)

            self.personalization_options[key] = checkbox

        layout.addWidget(personalization_group)

        # 设置操作按钮
        settings_buttons = QFrame()
        settings_buttons_layout = QHBoxLayout(settings_buttons)

        save_settings_btn = QPushButton("保存设置")
        save_settings_btn.clicked.connect(self._save_settings)
        settings_buttons_layout.addWidget(save_settings_btn)

        load_settings_btn = QPushButton("加载设置")
        load_settings_btn.clicked.connect(self._load_settings)
        settings_buttons_layout.addWidget(load_settings_btn)

        reset_settings_btn = QPushButton("重置设置")
        reset_settings_btn.clicked.connect(self._reset_settings)
        settings_buttons_layout.addWidget(reset_settings_btn)

        settings_buttons_layout.addStretch()

        layout.addWidget(settings_buttons)
        layout.addStretch()

        return widget

    def _create_feedback_tab(self) -> QWidget:
        """创建反馈管理标签页"""
        widget = QWidget()
        layout = QVBoxLayout(widget)

        # 反馈统计
        stats_group = QGroupBox("反馈统计")
        stats_layout = QGridLayout(stats_group)

        self.feedback_stats = {}
        stats_items = [
            ("总反馈数", "total_feedback", 0, 0),
            ("正面反馈", "positive_feedback", 0, 1),
            ("负面反馈", "negative_feedback", 0, 2),
            ("平均评分", "average_rating", 1, 0),
            ("推荐准确率(未统计)", "accuracy_rate", 1, 1),
            ("用户满意度", "satisfaction_rate", 1, 2)
        ]

        for label, key, row, col in stats_items:
            stats_layout.addWidget(QLabel(f"{label}:"), row, col * 2)

            value_label = QLabel("--")
            value_label.setStyleSheet("font-weight: bold; color: #2E86AB; font-size: 14px;")
            stats_layout.addWidget(value_label, row, col * 2 + 1)

            self.feedback_stats[key] = value_label

        # 数据来源标识
        self.feedback_data_source_label = QLabel("数据来源: 数据库")
        self.feedback_data_source_label.setStyleSheet("color: #666; font-size: 11px; font-style: italic;")
        stats_layout.addWidget(self.feedback_data_source_label, 2, 0, 1, 6)

        layout.addWidget(stats_group)

        # 反馈历史
        history_group = QGroupBox("反馈历史")
        history_layout = QVBoxLayout(history_group)

        # 反馈过滤
        filter_panel = QFrame()
        filter_layout = QHBoxLayout(filter_panel)

        filter_layout.addWidget(QLabel("反馈类型:"))
        self.feedback_type_filter = QComboBox()
        self.feedback_type_filter.addItems(["全部", "正面", "负面", "中性"])
        self.feedback_type_filter.currentIndexChanged.connect(lambda _i:self._refresh_feedback_table())
        filter_layout.addWidget(self.feedback_type_filter)

        filter_layout.addWidget(QLabel("推荐类型:"))
        self.feedback_rec_type_filter = QComboBox()
        self.feedback_rec_type_filter.addItems(["全部", "股票", "策略", "指标"])
        self.feedback_rec_type_filter.currentIndexChanged.connect(lambda _i:self._refresh_feedback_table())
        filter_layout.addWidget(self.feedback_rec_type_filter)

        filter_layout.addStretch()

        # 导出反馈按钮
        export_feedback_btn = QPushButton("导出反馈")
        export_feedback_btn.clicked.connect(self._export_feedback)
        filter_layout.addWidget(export_feedback_btn)

        history_layout.addWidget(filter_panel)

        # 反馈列表
        self.feedback_table = QTableWidget()
        self.feedback_table.setColumnCount(6)
        self.feedback_table.setHorizontalHeaderLabels([
            "时间", "推荐内容", "反馈类型", "评分", "评论", "处理状态"
        ])
        history_layout.addWidget(self.feedback_table)

        layout.addWidget(history_group)

        return widget

    def _create_bettafish_dashboard_tab(self) -> QWidget:
        """创建BettaFish仪表板标签页"""
        widget = QWidget()
        layout = QVBoxLayout(widget)
        
        if BettaFishDashboard is None:
            info_frame = QFrame()
            info_layout = QVBoxLayout(info_frame)
            info_label = QLabel("BettaFish仪表板组件暂不可用")
            info_label.setAlignment(Qt.AlignCenter)
            info_label.setStyleSheet("color: #888; font-size: 14px;")
            info_layout.addWidget(info_label)
            layout.addWidget(info_frame)
            return widget
        
        try:
            # 创建BettaFish仪表板组件 (监控服务由 Dashboard 内部从容器自解析, 无需外部传入)
            if self._bettafish_agent:
                self.bettafish_dashboard = BettaFishDashboard(
                    parent=widget, 
                    bettafish_agent=self._bettafish_agent
                )
            else:
                # 如果没有提供BettaFish相关组件，显示提示信息
                info_frame = QFrame()
                info_layout = QVBoxLayout(info_frame)
                
                info_label = QLabel("BettaFish多智能体系统未初始化")
                info_label.setAlignment(Qt.AlignCenter)
                info_label.setStyleSheet("font-size: 16px; color: #7F8C8D; padding: 50px;")
                info_layout.addWidget(info_label)
                
                # 初始化按钮
                init_button = QPushButton("初始化BettaFish系统")
                init_button.setStyleSheet("""
                    QPushButton {
                        background-color: #3498DB;
                        color: white;
                        border: none;
                        padding: 10px 20px;
                        border-radius: 5px;
                        font-size: 14px;
                        font-weight: bold;
                    }
                    QPushButton:hover {
                        background-color: #2980B9;
                    }
                """)
                init_button.clicked.connect(self._initialize_bettafish_system)
                info_layout.addWidget(init_button)
                
                self.bettafish_dashboard = info_frame
            
            layout.addWidget(self.bettafish_dashboard)
            
        except Exception as e:
            logger.error(f"创建BettaFish仪表板失败: {e}")
            # 创建错误提示
            error_frame = QFrame()
            error_layout = QVBoxLayout(error_frame)
            
            error_label = QLabel(f"加载BettaFish仪表板失败:\n{str(e)}")
            error_label.setAlignment(Qt.AlignCenter)
            error_label.setStyleSheet("font-size: 14px; color: #E74C3C; padding: 30px;")
            error_layout.addWidget(error_label)
            
            layout.addWidget(error_frame)
            
        return widget

    def _initialize_bettafish_system(self):
        """初始化BettaFish系统"""
        try:
            logger.info("正在初始化BettaFish系统...")
            
            # 创建BettaFish Agent
            if not self._bettafish_agent:
                self._bettafish_agent = BettaFishAgent()
                logger.info("BettaFish Agent创建成功")
            
            if not self._monitoring_service:
                from core.containers import get_service_container
                container = get_service_container()
                self._monitoring_service = container.resolve(BettaFishMonitoringService)
                logger.info("从服务容器获取BettaFish监控服务成功")
            
            # 重新创建仪表板
            if BettaFishDashboard is None:
                logger.warning("BettaFishDashboard 组件不可用，跳过仪表板重建")
                return
            
            if hasattr(self, 'bettafish_dashboard'):
                self.bettafish_dashboard.setParent(None)
                
            self.bettafish_dashboard = BettaFishDashboard(
                parent=self,
                bettafish_agent=self._bettafish_agent
            )
            
            # 替换仪表板显示
            main_layout = self.layout()
            old_dashboard = None
            for i in range(main_layout.count()):
                widget = main_layout.itemAt(i).widget()
                if widget and hasattr(widget, 'layout'):
                    # 查找BettaFish仪表板标签页并替换
                    pass
            
            # 简化处理：直接刷新标签页
            QMessageBox.information(self, "提示", "BettaFish Agent与监控服务已初始化；仪表板组件已创建但未嵌入当前布局显示")
            
        except Exception as e:
            logger.error(f"初始化BettaFish系统失败: {e}")
            show_user_error(self, "错误", e, context='初始化失败:', level='critical')


    def _load_hybrid_recommendations(self):
        """加载混合推荐（支持资产类型）"""
        try:
            # 在UI中显示正在加载的状态
            self._show_loading_message("正在加载混合推荐...")

            # 获取当前用户ID和上下文信息
            user_id = self._get_current_user_id()
            context = {
                'category': 'all',
                'time': datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            }
            
            # 如果有当前资产类型，添加到上下文中
            if self.current_asset_type:
                context['asset_type'] = self.current_asset_type.value if hasattr(self.current_asset_type, 'value') else str(self.current_asset_type)
            
            # 创建推荐参数
            params = {
                'user_ids': [user_id] if user_id else [],
                'context': context,
                'stock_codes': []
            }
            
            # 创建后台任务加载混合推荐
            from PyQt5.QtCore import QThreadPool
            
            # 清理旧的 hybrid_worker
            if hasattr(self, 'hybrid_worker') and self.hybrid_worker is not None:
                if hasattr(self.hybrid_worker, 'signals'):
                    try:
                        self.hybrid_worker.signals.disconnect()
                    except Exception as e:
                        logger.warning(f"断开旧 hybrid_worker 信号连接失败: {e}")
                (self.hybrid_worker.deleteLater() if hasattr(self.hybrid_worker, 'deleteLater') else None)
            
            self.hybrid_worker = HybridRecommendationWorker(params)
            self.hybrid_worker.signals.recommendations_ready.connect(self._display_hybrid_recommendations)
            self.hybrid_worker.signals.error_occurred.connect(self._handle_hybrid_error)
            self.hybrid_worker.signals.finished.connect(lambda: logger.info("混合推荐加载完成"))
            
            # 使用线程池执行任务
            QThreadPool.globalInstance().start(self.hybrid_worker)

        except Exception as e:
            logger.error(f"加载混合推荐失败: {e}")
            self._show_error_message(f"加载混合推荐失败: {str(e)}")

    def _show_loading_message(self, message):
        """显示加载消息"""
        # 清空卡片容器
        self._clear_layout(self.hybrid_cards_layout)
        
        # 创建加载消息卡片
        loading_widget = QWidget()
        loading_layout = QVBoxLayout(loading_widget)
        loading_layout.setAlignment(Qt.AlignCenter)
        
        loading_label = QLabel(message)
        loading_label.setAlignment(Qt.AlignCenter)
        loading_label.setStyleSheet("font-size: 16px; color: #7F8C8D; font-weight: bold;")
        
        # 添加旋转动画效果
        loading_movie = QMovie(":/loading.gif")
        loading_movie.setScaledSize(QSize(50, 50))
        loading_label.setMovie(loading_movie)
        loading_movie.start()
        
        loading_layout.addWidget(loading_label)
        self.hybrid_cards_layout.addWidget(loading_widget, 0, 0, Qt.AlignCenter)

    def _show_error_message(self, message):
        """显示错误消息"""
        # 清空卡片容器
        self._clear_layout(self.hybrid_cards_layout)
        
        # 创建错误消息卡片
        error_widget = QWidget()
        error_layout = QVBoxLayout(error_widget)
        error_layout.setAlignment(Qt.AlignCenter)
        
        error_label = QLabel(f"❌ {message}")
        error_label.setAlignment(Qt.AlignCenter)
        error_label.setStyleSheet("font-size: 16px; color: #E74C3C; font-weight: bold;")
        
        # 添加重试按钮
        retry_btn = QPushButton("重试")
        retry_btn.setStyleSheet("""
            QPushButton {
                background-color: #3498DB;
                color: white;
                border: none;
                padding: 8px 16px;
                border-radius: 4px;
                font-weight: bold;
            }
            QPushButton:hover {
                background-color: #2980B9;
            }
        """)
        retry_btn.clicked.connect(self._load_hybrid_recommendations)
        
        error_layout.addWidget(error_label)
        error_layout.addWidget(retry_btn)
        
        self.hybrid_cards_layout.addWidget(error_widget, 0, 0, Qt.AlignCenter)

    def _clear_layout(self, layout):
        """清空布局
        
        Args:
            layout: 要清空的布局对象
            
        Returns:
            int: 清空的组件数量
        """
        try:
            cleared_count = 0
            while layout.count():
                child = layout.takeAt(0)
                if child.widget():
                    child.widget().deleteLater()
                    cleared_count += 1
            logger.debug(f"清空了 {cleared_count} 个组件")
            return cleared_count
        except Exception as e:
            logger.error(f"清空布局失败: {e}")
            return 0

    def _display_hybrid_recommendations(self, recommendations):
        """显示混合推荐结果"""
        try:
            # 清空之前的推荐卡片
            self._clear_layout(self.hybrid_cards_layout)
            
            # 如果没有推荐结果，显示空状态
            if not recommendations:
                empty_widget = QWidget()
                empty_layout = QVBoxLayout(empty_widget)
                empty_layout.setAlignment(Qt.AlignCenter)
                
                empty_label = QLabel("暂无混合推荐结果")
                empty_label.setAlignment(Qt.AlignCenter)
                empty_label.setStyleSheet("font-size: 16px; color: #7F8C8D; font-weight: bold;")
                
                # 添加获取推荐按钮
                get_recommendations_btn = QPushButton("获取推荐")
                get_recommendations_btn.setStyleSheet("""
                    QPushButton {
                        background-color: #3498DB;
                        color: white;
                        border: none;
                        padding: 8px 16px;
                        border-radius: 4px;
                        font-weight: bold;
                    }
                    QPushButton:hover {
                        background-color: #2980B9;
                    }
                """)
                get_recommendations_btn.clicked.connect(self._load_hybrid_recommendations)
                
                empty_layout.addWidget(empty_label)
                empty_layout.addWidget(get_recommendations_btn)
                
                self.hybrid_cards_layout.addWidget(empty_widget, 0, 0, Qt.AlignCenter)
                return
            
            # 创建推荐卡片
            row, col = 0, 0
            for recommendation in recommendations:
                # 转换推荐数据格式为卡片所需格式
                card_data = {
                    'title': recommendation.get('title', '未知推荐'),
                    'description': recommendation.get('description', ''),
                    'score': recommendation.get('score'),
                    'type': 'hybrid',
                    'source': recommendation.get('source', 'unknown'),
                    'data': recommendation
                }
                
                # 创建推荐卡片
                card = RecommendationCard(card_data)
                card.card_clicked.connect(self._on_hybrid_card_clicked)
                card.action_clicked.connect(self._on_hybrid_action_clicked)
                
                # 添加到网格布局
                self.hybrid_cards_layout.addWidget(card, row, col)
                
                # 更新网格位置
                col += 1
                if col >= 4:  # 每行最多4个卡片
                    col = 0
                    row += 1
            
            logger.info(f"显示了 {len(recommendations)} 个混合推荐结果")
            
        except Exception as e:
            logger.error(f"显示混合推荐结果失败: {e}")
            self._show_error_message(f"显示混合推荐结果失败: {str(e)}")

    def _handle_hybrid_error(self, error_message):
        """处理混合推荐错误"""
        logger.error(f"混合推荐加载失败: {error_message}")
        self._show_error_message(error_message)

    def _on_hybrid_card_clicked(self, recommendation_data):
        """处理混合推荐卡片点击"""
        logger.info(f"用户点击了混合推荐: {recommendation_data.get('title', '未知')}")
        
        # 发出推荐选择信号
        self.recommendation_selected.emit(recommendation_data)
        
        # 记录用户交互
        self._record_user_interaction("click", recommendation_data)
        
        # 更新推荐详情显示
        self._update_recommendation_detail_display(recommendation_data)
    
    def _update_recommendation_detail_display(self, recommendation_data):
        """更新推荐详情显示"""
        try:
            # 这里可以更新某个状态显示区域，显示当前选中的推荐详情
            # 例如更新状态栏或某个信息面板
            title = recommendation_data.get('title', '未知推荐')
            score = recommendation_data.get('score')
            rec_type = recommendation_data.get('type', 'unknown')
            _ss = f"{score:.1f}" if isinstance(score,(int,float)) else "N/A"
            logger.info(f"当前选中推荐: {title}, 评分: {_ss}, 类型: {rec_type}")
            
        except Exception as e:
            logger.error(f"更新推荐详情显示失败: {e}")
        
    def _on_hybrid_action_clicked(self, action, recommendation_data):
        """处理混合推荐操作按钮点击"""
        logger.info(f"用户对混合推荐执行了操作: {action}")
        
        # 根据操作类型执行不同逻辑
        if action == "view_detail":
            # 显示推荐详情
            self._show_recommendation_detail(recommendation_data)
            
            # 记录用户行为
            self._record_user_interaction("view_detail", recommendation_data)
    
        
    def _record_user_interaction(self, action, recommendation_data):
        """
        记录用户交互
        
        此方法记录用户与推荐系统的交互行为，包括：
        1. 点击推荐
        2. 查看推荐详情
        3. 提交反馈
        4. 其他交互行为
        
        记录内容包括：
        - 交互类型（action）
        - 推荐ID（recommendation_id）
        - 推荐类型（recommendation_type）
        - 交互时间（timestamp）
        
        数据管理：
        - 交互记录保存在 self.recommendation_history 中
        - 同时通过推荐引擎保存到数据库
        - 最多保留 1000 条记录，超出后删除最早的记录
        - 这些数据可用于训练推荐模型，提高推荐准确性
        
        注意：此方法会记录日志，方便调试和追踪
        """
        try:
            # 步骤 1: 创建交互记录
            # 创建一个字典，包含交互的所有相关信息
            interaction = {
                'action': action,  # 交互类型，如 'click', 'view', 'feedback' 等
                'recommendation_id': recommendation_data.get('id', ''),  # 推荐ID
                'recommendation_type': recommendation_data.get('type', 'unknown'),  # 推荐类型
                'timestamp': datetime.now().isoformat()  # 交互时间（ISO格式）
            }
            
            # 步骤 2: 添加到推荐历史
            # 将交互记录添加到推荐历史列表中
            self.recommendation_history.append(interaction)
            
            # 步骤 3: 限制历史记录数量
            # 为了防止内存膨胀，最多保留 1000 条记录
            # 如果超出限制，删除最早的记录（使用切片操作）
            if len(self.recommendation_history) > 1000:
                self.recommendation_history = self.recommendation_history[-1000:]
            
            # 步骤 4: 通过推荐引擎保存到数据库
            # 将交互数据保存到数据库，用于后续的模型训练
            if self.recommendation_engine:
                from core.services.smart_recommendation_engine import UserInteraction
                user_interaction = UserInteraction(
                    user_id=self._get_current_user_id(),
                    item_id=recommendation_data.get('id', ''),
                    interaction_type=action,
                    timestamp=datetime.now(),
                    duration=None,
                    rating=None,
                    context={
                        'recommendation_type': recommendation_data.get('type', 'unknown'),
                        'title': recommendation_data.get('title', '')
                    }
                )
                self.recommendation_engine.add_user_interaction(user_interaction)
            
            # 步骤 5: 记录日志
            # 记录交互日志，方便调试和追踪
            logger.info(f"记录用户交互: {action}, 推荐ID: {recommendation_data.get('id', '')}")
            
        except Exception as e:
            # 如果记录交互失败，记录错误日志
            logger.error(f"记录用户交互失败: {e}")
        
    def _warm_hybrid_cache(self):
        """预热混合推荐缓存"""
        try:
            # 显示预热状态
            self.warm_cache_btn.setEnabled(False)
            self.warm_cache_btn.setText("正在预热...")
            
            # 获取当前用户ID和上下文信息
            user_id = self._get_current_user_id()
            context = {'category': 'all', 'time': datetime.now().strftime('%Y-%m-%d %H:%M:%S')}
            
            # 创建预热参数
            params = {
                'user_ids': [user_id] if user_id else [],
                'context': context,
                'stock_codes': []
            }
            
            # 创建后台任务预热缓存
            from PyQt5.QtCore import QThreadPool
            
            # 清理旧的 cache_warmup_worker
            if hasattr(self, 'cache_warmup_worker') and self.cache_warmup_worker is not None:
                if hasattr(self.cache_warmup_worker, 'signals'):
                    try:
                        self.cache_warmup_worker.signals.disconnect()
                    except Exception as e:
                        logger.warning(f"断开旧 cache_warmup_worker 信号连接失败: {e}")
                (self.cache_warmup_worker.deleteLater() if hasattr(self.cache_warmup_worker, 'deleteLater') else None)
            
            self.cache_warmup_worker = CacheWarmupWorker(params)
            self.cache_warmup_worker.signals.success.connect(self._on_cache_warmup_success)
            self.cache_warmup_worker.signals.error_occurred.connect(self._on_cache_warmup_error)
            self.cache_warmup_worker.signals.finished.connect(lambda: logger.info("缓存预热完成"))
            
            # 使用线程池执行任务
            QThreadPool.globalInstance().start(self.cache_warmup_worker)
            
        except Exception as e:
            logger.error(f"预热缓存失败: {e}")
            self._on_cache_warmup_error(str(e))
            
    def _clear_hybrid_cache(self):
        """清空混合推荐缓存"""
        try:
            # 显示清空状态
            self.clear_cache_btn.setEnabled(False)
            self.clear_cache_btn.setText("正在清空...")
            
            # 创建后台任务清空缓存
            from PyQt5.QtCore import QThreadPool
            
            # 清理旧的 cache_clear_worker
            if hasattr(self, 'cache_clear_worker') and self.cache_clear_worker is not None:
                if hasattr(self.cache_clear_worker, 'signals'):
                    try:
                        self.cache_clear_worker.signals.disconnect()
                    except Exception as e:
                        logger.warning(f"断开旧 cache_clear_worker 信号连接失败: {e}")
                (self.cache_clear_worker.deleteLater() if hasattr(self.cache_clear_worker, 'deleteLater') else None)
            
            self.cache_clear_worker = CacheClearWorker()
            self.cache_clear_worker.signals.success.connect(self._on_cache_clear_success)
            self.cache_clear_worker.signals.error_occurred.connect(self._on_cache_clear_error)
            self.cache_clear_worker.signals.finished.connect(lambda: logger.info("缓存清空完成"))
            
            # 使用线程池执行任务
            QThreadPool.globalInstance().start(self.cache_clear_worker)
            
        except Exception as e:
            logger.error(f"清空缓存失败: {e}")
            self._on_cache_clear_error(str(e))
            
    def _get_cache_statistics(self):
        """获取缓存统计信息"""
        try:
            # 显示获取状态
            self.cache_stats_btn.setEnabled(False)
            self.cache_stats_btn.setText("正在获取...")
            
            # 创建后台任务获取缓存统计
            from PyQt5.QtCore import QThreadPool
            
            # 清理旧的 cache_stats_worker
            if hasattr(self, 'cache_stats_worker') and self.cache_stats_worker is not None:
                if hasattr(self.cache_stats_worker, 'signals'):
                    try:
                        self.cache_stats_worker.signals.disconnect()
                    except Exception as e:
                        logger.warning(f"断开旧 cache_stats_worker 信号连接失败: {e}")
                (self.cache_stats_worker.deleteLater() if hasattr(self.cache_stats_worker, 'deleteLater') else None)
            
            self.cache_stats_worker = CacheStatsWorker()
            self.cache_stats_worker.signals.success.connect(self._on_cache_stats_success)
            self.cache_stats_worker.signals.error_occurred.connect(self._on_cache_stats_error)
            self.cache_stats_worker.signals.finished.connect(lambda: logger.info("缓存统计获取完成"))
            
            # 使用线程池执行任务
            QThreadPool.globalInstance().start(self.cache_stats_worker)
            
        except Exception as e:
            logger.error(f"获取缓存统计失败: {e}")
            self._on_cache_stats_error(str(e))
            
    def _on_cache_warmup_success(self, message):
        """缓存预热完成"""
        logger.info(f"缓存预热完成: {message}")
        
        # 恢复按钮状态
        self.warm_cache_btn.setEnabled(True)
        self.warm_cache_btn.setText("预热缓存")
        
        # 显示成功消息
        self._show_message("缓存预热成功", "success")
        
    def _on_cache_warmup_error(self, error_message):
        """缓存预热错误"""
        logger.error(f"缓存预热失败: {error_message}")
        
        # 恢复按钮状态
        self.warm_cache_btn.setEnabled(True)
        self.warm_cache_btn.setText("预热缓存")
        
        # 显示错误消息
        self._show_message(f"缓存预热失败: {error_message}", "error")
        
    def _on_cache_clear_success(self, message):
        """缓存清空完成"""
        logger.info(f"缓存清空完成: {message}")
        
        # 恢复按钮状态
        self.clear_cache_btn.setEnabled(True)
        self.clear_cache_btn.setText("清空缓存")
        
        # 显示成功消息
        self._show_message("缓存清空成功", "success")
        
    def _on_cache_clear_error(self, error_message):
        """缓存清空错误"""
        logger.error(f"缓存清空失败: {error_message}")
        
        # 恢复按钮状态
        self.clear_cache_btn.setEnabled(True)
        self.clear_cache_btn.setText("清空缓存")
        
        # 显示错误消息
        self._show_message(f"缓存清空失败: {error_message}", "error")
        
    def _on_cache_stats_success(self, message):
        """缓存统计获取完成"""
        logger.info(f"缓存统计获取完成: {message}")
        
        # 恢复按钮状态
        self.cache_stats_btn.setEnabled(True)
        self.cache_stats_btn.setText("缓存统计")
        
        # 获取统计数据
        if hasattr(self, 'cache_stats_worker'):
            stats = self.cache_stats_worker.get_stats_data()
            if stats:
                self._show_cache_statistics(stats)
            else:
                self._show_message("缓存统计获取成功，但无统计数据", "info")
        else:
            self._show_message("缓存统计获取成功", "success")
        
    def _on_cache_stats_error(self, error_message):
        """缓存统计获取错误"""
        logger.error(f"获取缓存统计失败: {error_message}")
        
        # 恢复按钮状态
        self.cache_stats_btn.setEnabled(True)
        self.cache_stats_btn.setText("缓存统计")
        
        # 显示错误消息
        self._show_message(f"获取缓存统计失败: {error_message}", "error")
        
    def _show_message(self, message, message_type="info"):
        """显示消息提示
        
        Args:
            message: 消息内容
            message_type: 消息类型 ("info", "success", "warning", "error", "question")
        """
        try:
            from PyQt5.QtWidgets import QMessageBox
            
            if message_type == "info":
                self.show_info_message("信息", message)
            elif message_type == "success":
                self.show_info_message("成功", message)
            elif message_type == "warning":
                self.show_warning_message("警告", message)
            elif message_type == "error":
                self.show_error_message("错误", message)
            elif message_type == "question":
                result = self.show_question_message("确认", message)
                return result
            else:
                # 默认使用信息框
                self.show_info_message("信息", message)
                
        except Exception as e:
            # 如果消息框显示失败，记录到日志
            logger.error(f"显示消息提示失败: {e}")
            # 退回到控制台输出
            logger.info(f"[{message_type}] {message}")

    def show_info_message(self, title: str, message: str, parent=None) -> int:
        """显示信息消息框
        
        Args:
            title: 对话框标题
            message: 消息内容
            parent: 父窗口
            
        Returns:
            int: 用户选择结果
        """
        if parent is None:
            parent = self

        msg_box = QMessageBox(parent)
        msg_box.setWindowTitle(title)
        msg_box.setText(message)
        msg_box.setIcon(QMessageBox.Information)
        msg_box.setStandardButtons(QMessageBox.Ok)

        # 应用样式
        msg_box.setStyleSheet("""
            QMessageBox {
                background-color: white;
                font-size: 12px;
            }
            QMessageBox QPushButton {
                background-color: #1976D2;
                color: white;
                border: none;
                padding: 8px 16px;
                border-radius: 4px;
                min-width: 80px;
            }
            QMessageBox QPushButton:hover {
                background-color: #1565C0;
            }
        """)

        return msg_box.exec_()

    def show_warning_message(self, title: str, message: str, parent=None) -> int:
        """显示警告消息框"""
        if parent is None:
            parent = self

        msg_box = QMessageBox(parent)
        msg_box.setWindowTitle(title)
        msg_box.setText(message)
        msg_box.setIcon(QMessageBox.Warning)
        msg_box.setStandardButtons(QMessageBox.Ok)

        msg_box.setStyleSheet("""
            QMessageBox {
                background-color: white;
                font-size: 12px;
            }
            QMessageBox QPushButton {
                background-color: #FF9800;
                color: white;
                border: none;
                padding: 8px 16px;
                border-radius: 4px;
                min-width: 80px;
            }
            QMessageBox QPushButton:hover {
                background-color: #F57C00;
            }
        """)

        return msg_box.exec_()

    def show_error_message(self, title: str, message: str, parent=None) -> int:
        """显示错误消息框"""
        if parent is None:
            parent = self

        msg_box = QMessageBox(parent)
        msg_box.setWindowTitle(title)
        msg_box.setText(message)
        msg_box.setIcon(QMessageBox.Critical)
        msg_box.setStandardButtons(QMessageBox.Ok)

        msg_box.setStyleSheet("""
            QMessageBox {
                background-color: white;
                font-size: 12px;
            }
            QMessageBox QPushButton {
                background-color: #F44336;
                color: white;
                border: none;
                padding: 8px 16px;
                border-radius: 4px;
                min-width: 80px;
            }
            QMessageBox QPushButton:hover {
                background-color: #D32F2F;
            }
        """)

        return msg_box.exec_()

    def show_question_message(self, title: str, message: str, parent=None) -> int:
        """显示询问消息框

        Returns:
            int: QMessageBox.Yes 或 QMessageBox.No
        """
        if parent is None:
            parent = self

        msg_box = QMessageBox(parent)
        msg_box.setWindowTitle(title)
        msg_box.setText(message)
        msg_box.setIcon(QMessageBox.Question)
        msg_box.setStandardButtons(QMessageBox.Yes | QMessageBox.No)

        msg_box.setStyleSheet("""
            QMessageBox {
                background-color: white;
                font-size: 12px;
            }
            QMessageBox QPushButton {
                color: white;
                border: none;
                padding: 8px 16px;
                border-radius: 4px;
                min-width: 80px;
            }
            QMessageBox QPushButton[text="Yes"] {
                background-color: #4CAF50;
            }
            QMessageBox QPushButton[text="Yes"]:hover {
                background-color: #45A049;
            }
            QMessageBox QPushButton[text="No"] {
                background-color: #F44336;
            }
            QMessageBox QPushButton[text="No"]:hover {
                background-color: #D32F2F;
            }
        """)

        return msg_box.exec_()
        
    def _show_cache_statistics(self, stats):
        """显示缓存统计信息
        
        Args:
            stats: 缓存统计数据字典
        """
        try:
            # QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QTextEdit, QScrollArea 已在顶部导入
            from PyQt5.QtCore import Qt
            
            # 创建对话框
            dialog = QDialog(self)
            dialog.setWindowTitle("缓存统计信息")
            dialog.setFixedSize(500, 400)
            dialog.setModal(True)
            
            # 主布局
            main_layout = QVBoxLayout(dialog)
            main_layout.setSpacing(10)
            
            # 标题
            title_label = QLabel("缓存统计信息")
            title_label.setFont(QFont("Arial", 14, QFont.Bold))
            title_label.setAlignment(Qt.AlignCenter)
            title_label.setStyleSheet("color: #1976D2; margin: 10px;")
            main_layout.addWidget(title_label)
            
            # 创建滚动区域
            scroll_area = QScrollArea()
            scroll_area.setWidgetResizable(True)
            scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            main_layout.addWidget(scroll_area)
            
            # 内容容器
            content_widget = QWidget()
            content_layout = QVBoxLayout(content_widget)
            content_layout.setSpacing(8)
            
            # 如果没有统计数据
            if not stats:
                no_data_label = QLabel("暂无缓存统计数据")
                no_data_label.setAlignment(Qt.AlignCenter)
                no_data_label.setStyleSheet("color: #7F8C8D; font-style: italic; padding: 20px;")
                content_layout.addWidget(no_data_label)
            else:
                # 添加统计信息
                for idx, (key, value) in enumerate(stats.items()):
                    formatted_key = key.replace('_', ' ').title()
                    
                    item_layout = QHBoxLayout()
                    
                    key_label = QLabel(f"{formatted_key}:")
                    key_label.setMinimumWidth(120)
                    key_label.setFont(QFont("Arial", 10, QFont.Bold))
                    
                    value_label = QLabel(str(value))
                    value_label.setFont(QFont("Arial", 10))
                    value_label.setStyleSheet("color: #2C3E50;")
                    
                    if isinstance(value, (int, float)):
                        if 'size' in key.lower() or 'count' in key.lower():
                            value_label.setStyleSheet("color: #E67E22; font-weight: bold;")
                        elif 'rate' in key.lower() or 'hit' in key.lower():
                            value_label.setStyleSheet("color: #27AE60; font-weight: bold;")
                        elif 'error' in key.lower() or 'fail' in key.lower():
                            value_label.setStyleSheet("color: #E74C3C; font-weight: bold;")
                    
                    item_layout.addWidget(key_label)
                    item_layout.addWidget(value_label)
                    item_layout.addStretch()
                    
                    if idx < len(stats) - 1:
                        separator = QLabel()
                        separator.setFixedHeight(1)
                        separator.setStyleSheet("background-color: #E0E0E0; margin: 5px 0px;")
                        content_layout.addWidget(separator)
                    
                    content_layout.addLayout(item_layout)
            
            # 添加刷新时间
            refresh_time = QLabel(f"更新时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
            refresh_time.setStyleSheet("color: #95A5A6; font-size: 9px; margin-top: 10px;")
            refresh_time.setAlignment(Qt.AlignRight)
            content_layout.addWidget(refresh_time)
            
            scroll_area.setWidget(content_widget)
            
            # 按钮区域
            button_layout = QHBoxLayout()
            button_layout.addStretch()
            
            refresh_btn = QPushButton("刷新")
            refresh_btn.setStyleSheet("""
                QPushButton {
                    background-color: #3498DB;
                    color: white;
                    border: none;
                    padding: 8px 16px;
                    border-radius: 4px;
                    min-width: 80px;
                }
                QPushButton:hover {
                    background-color: #2980B9;
                }
            """)
            refresh_btn.clicked.connect(lambda: self._refresh_cache_statistics(dialog))
            
            close_btn = QPushButton("关闭")
            close_btn.setStyleSheet("""
                QPushButton {
                    background-color: #95A5A6;
                    color: white;
                    border: none;
                    padding: 8px 16px;
                    border-radius: 4px;
                    min-width: 80px;
                }
                QPushButton:hover {
                    background-color: #7F8C8D;
                }
            """)
            close_btn.clicked.connect(dialog.accept)
            
            button_layout.addWidget(refresh_btn)
            button_layout.addWidget(close_btn)
            main_layout.addLayout(button_layout)
            
            # 显示对话框
            dialog.exec_()
            
        except Exception as e:
            logger.error(f"显示缓存统计信息失败: {e}")
            self._show_message(f"显示缓存统计信息失败: {str(e)}", "error")
    
    def _refresh_cache_statistics(self, dialog):
        """刷新缓存统计信息
        
        Args:
            dialog: 统计信息对话框
        """
        try:
            # 关闭当前对话框
            dialog.accept()
            
            # 重新获取缓存统计
            self._get_cache_statistics()
            
        except Exception as e:
            logger.error(f"刷新缓存统计失败: {e}")
            self._show_message(f"刷新缓存统计失败: {str(e)}", "error")

    def _get_current_user_id(self) -> str:
        """获取当前用户ID"""
        try:
            # 尝试从配置服务获取用户ID
            if self._config_service is not None:
                user_id = self._config_service.get('user.id')
                if user_id:
                    logger.debug(f"从配置服务获取用户ID: {user_id}")
                    return user_id
            
            # 尝试从用户偏好中获取用户ID
            if 'user_id' in self.user_preferences:
                user_id = self.user_preferences['user_id']
                logger.debug(f"从用户偏好获取用户ID: {user_id}")
                return user_id
            
            # 使用默认用户ID
            default_user_id = "user_1"
            logger.warning(f"未找到用户ID，使用默认值: {default_user_id}")
            return default_user_id
            
        except Exception as e:
            logger.error(f"获取当前用户ID失败: {e}")
            return "user_1"

    def _initialize_event_subscriptions(self):
        """初始化事件订阅"""
        try:
            from core.events import get_event_bus, AssetTypeChangedEvent

            event_bus = get_event_bus()

            # 订阅资产类型变更事件
            event_bus.subscribe(AssetTypeChangedEvent, self._on_asset_type_changed)

            logger.info("智能推荐面板事件订阅初始化完成")

        except Exception as e:
            logger.error(f"初始化事件订阅失败: {e}")

    def _on_asset_type_changed(self, event):
        """处理资产类型变更事件"""
        try:
            old_type = event.old_asset_type
            new_type = event.new_asset_type
            source = event.source

            logger.info(f"智能推荐面板收到资产类型变更事件: {old_type} → {new_type} (来源: {source})")

            # 更新当前资产类型
            self.current_asset_type = new_type

            # 重新加载推荐引擎的数据
            if self.recommendation_engine:
                logger.info(f"重新加载推荐引擎数据，资产类型: {new_type}")
                self._reload_asset_content_items(new_type)

                # 重新加载推荐（使用新的资产类型）
                self._update_recommendations()

        except Exception as e:
            logger.error(f"处理资产类型变更事件失败: {e}")

    def _create_update_timer(self):
        """创建更新定时器（确保在主Qt线程中创建）"""
        if self.update_timer is None:
            self.update_timer = QTimer(self)
            self.update_timer.timeout.connect(self._update_recommendations)
            self.update_timer.start(self.update_interval * 60 * 1000)
            logger.debug("定时器创建成功，避免QObject::startTimer警告")

    def _load_initial_recommendations(self):
        """加载初始推荐（使用真实推荐引擎）"""
        try:
            # 初始化推荐引擎（如果尚未初始化）
            if self.recommendation_engine is None:
                logger.info("初始化智能推荐引擎...")
                self.recommendation_engine = SmartRecommendationEngine()

            # 初始化引擎数据（无论引擎是否已存在，都要加载数据）
            if len(self.recommendation_engine.content_items) == 0:
                logger.info("推荐引擎内容项为空，开始初始化引擎数据...")
                self._initialize_recommendation_engine()
            else:
                logger.info(f"推荐引擎已有 {len(self.recommendation_engine.content_items)} 个内容项，跳过初始化")

            # 异步获取真实推荐
            logger.info("正在获取个性化推荐...")
            user_id = self._get_current_user_id()

            # 修复：使用QThread在后台执行推荐获取
            from PyQt5.QtCore import QThread, pyqtSignal

            class RecommendationWorker(QThread):
                """推荐加载工作线程"""
                finished = pyqtSignal(list)
                error = pyqtSignal(str)

                def __init__(self, engine, user_id, count, asset_type=None):
                    super().__init__()
                    self.engine = engine
                    self.user_id = user_id
                    self.count = count
                    self.asset_type = asset_type

                def run(self):
                    try:
                        logger.info(f"Worker线程开始执行，user_id={self.user_id}, count={self.count}, asset_type={self.asset_type}")

                        import asyncio
                        # 在线程中创建新的事件循环
                        loop = asyncio.new_event_loop()
                        asyncio.set_event_loop(loop)
                        logger.info("Worker线程：事件循环已创建")

                        # 执行异步获取推荐
                        logger.info("Worker线程：开始调用get_recommendations")
                        
                        # 准备参数
                        kwargs = {
                            'user_id': self.user_id,
                            'count': self.count
                        }
                        
                        # 如果指定了资产类型，添加到参数中
                        if self.asset_type:
                            from core.plugin_types import AssetType
                            from core.services.smart_recommendation_engine import asset_type_to_recommendation_type
                            
                            # 如果是字符串，转换为AssetType
                            if isinstance(self.asset_type, str):
                                asset_type_enum = AssetType(self.asset_type)
                            else:
                                asset_type_enum = self.asset_type
                            
                            kwargs['asset_type'] = asset_type_enum
                        
                        recommendations = loop.run_until_complete(
                            self.engine.get_recommendations(**kwargs)
                        )
                        logger.info(f"Worker线程：get_recommendations返回，结果数量={len(recommendations)}")

                        loop.close()
                        logger.info("Worker线程：发送finished信号")
                        self.finished.emit(recommendations)
                        logger.info("Worker线程：finished信号已发送")

                    except Exception as e:
                        logger.error(f"❌ 推荐加载线程执行失败: {e}")
                        import traceback
                        logger.error(traceback.format_exc())
                        self.error.emit(str(e))

            # 创建并启动工作线程
            try:
                # 清理旧的 _recommendation_worker
                if hasattr(self, '_recommendation_worker') and self._recommendation_worker is not None:
                    try:
                        self._recommendation_worker.finished.disconnect()
                        self._recommendation_worker.error.disconnect()
                    except Exception as e:
                        logger.warning(f"断开旧 _recommendation_worker 信号连接失败: {e}")
                    (self._recommendation_worker.deleteLater() if hasattr(self._recommendation_worker, 'deleteLater') else None)
                
                self._recommendation_worker = RecommendationWorker(
                    self.recommendation_engine,
                    user_id,
                    self.max_recommendations * 2,
                    self.current_asset_type
                )
                self._recommendation_worker.finished.connect(self._display_loaded_recommendations)
                self._recommendation_worker.error.connect(self._on_recommendation_load_error)
                self._recommendation_worker.start()

                logger.info("推荐加载线程已启动")
                return  # 立即返回，不阻塞UI

            except Exception as thread_error:
                logger.error(f"创建推荐加载线程失败: {thread_error}")
                import traceback
                logger.error(traceback.format_exc())
                # 降级：显示空状态
                self._show_empty_state(f"初始化失败: {thread_error}")

        except Exception as e:
            logger.error(f"加载推荐失败: {e}")
            logger.error(f"错误详情: {traceback.format_exc()}")
            # 显示空状态而不是Mock数据
            self._show_empty_state(str(e))

    # ==================== 真实数据处理方法 ====================

    def _on_recommendation_load_error(self, error_msg: str):
        """推荐加载错误处理"""
        logger.error(f"❌ 推荐加载错误回调被触发: {error_msg}")
        self._show_empty_state(f"加载失败: {error_msg}")

    def _display_loaded_recommendations(self, recommendations):
        """显示加载的推荐结果（异步回调）"""
        try:
            logger.info(f"_display_loaded_recommendations 被调用！原始推荐数量: {len(recommendations)}")

            # 检查推荐是否为空
            if not recommendations:
                logger.warning("推荐列表为空，显示空状态")
                self._show_empty_state("暂无推荐内容")
                return

            # 转换为显示格式
            formatted_recommendations = self._format_engine_recommendations(recommendations)
            logger.info(f"格式化后推荐数量: {len(formatted_recommendations)}")

            # 检查格式化后是否为空
            if not formatted_recommendations:
                logger.warning("格式化后推荐列表为空")
                self._show_empty_state("推荐格式化失败")
                return

            # 按类型分组显示
            self._display_recommendations_by_type(formatted_recommendations)
            logger.info("推荐卡片已显示")

            # 更新用户行为图表（使用真实统计数据）
            behavior_data = self._get_real_behavior_data()
            if behavior_data:
                self.behavior_chart.update_behavior_data(behavior_data)
                logger.info("用户行为图表已更新")

            # 更新反馈统计
            self._update_feedback_stats()
            logger.info("反馈统计已更新")

            logger.info(f"成功加载并显示了 {len(recommendations)} 个推荐")

        except Exception as e:
            logger.error(f"显示推荐失败: {e}")
            import traceback
            logger.error(traceback.format_exc())
            self._show_empty_state(str(e))

    def _initialize_recommendation_engine(self):
        """初始化推荐引擎数据（使用真实系统数据）"""
        try:
            logger.info("开始初始化推荐引擎数据...")

            # 1. 从系统获取真实股票数据
            stock_items_added = self._load_stock_content_items()
            logger.info(f"添加了 {stock_items_added} 个股票内容项")

            # 2. 添加策略内容（如果有）
            strategy_items_added = self._load_strategy_content_items()
            logger.info(f"添加了 {strategy_items_added} 个策略内容项")

            # 3. 添加指标内容
            indicator_items_added = self._load_indicator_content_items()
            logger.info(f"添加了 {indicator_items_added} 个指标内容项")

            # 4. 创建或更新用户画像
            self._create_user_profile()

            logger.info("推荐引擎数据初始化完成")

        except Exception as e:
            logger.error(f"初始化推荐引擎失败: {e}")
            import traceback
            logger.error(traceback.format_exc())

    def _load_stock_content_items(self, asset_type=None) -> int:
        """从UnifiedDataManager加载股票数据"""
        try:
            from core.containers import get_service_container
            from core.services.smart_recommendation_engine import ContentItem, RecommendationType
            from core.plugin_types import AssetType

            # 获取数据管理器（使用全局单例）
            container = get_service_container()
            data_manager = container.get('UnifiedDataManager')

            if not data_manager:
                logger.warning("UnifiedDataManager不可用，尝试直接实例化")
                from core.services.unified_data_manager import UnifiedDataManager
                data_manager = UnifiedDataManager()

            # 确定要加载的资产类型
            if asset_type is None:
                # 如果没有指定，使用当前资产类型
                asset_type = self.current_asset_type or AssetType.STOCK_A
            
            # 将 AssetType 枚举转换为字符串
            if isinstance(asset_type, AssetType):
                asset_type_str = asset_type.value
            else:
                asset_type_str = str(asset_type)

            logger.info(f"加载资产类型: {asset_type_str}")

            # 获取资产列表
            asset_list = data_manager.get_asset_list(asset_type_str)

            if asset_list.empty:
                logger.warning(f"{asset_type_str}资产列表为空")
                return 0

            # 添加资产内容项
            count = 0
            for idx, asset in asset_list.iterrows():
                asset_code = asset.get('code', asset.get('symbol', ''))
                asset_name = asset.get('name', '')

                if not asset_code:
                    continue

                # 过滤None值和空字符串，确保所有值都是有效字符串
                sector = asset.get('sector') or '未知'
                industry = asset.get('industry') or '未知'
                market = asset.get('market') or '未知'

                # 确定推荐类型
                asset_type_to_recommendation_type = {
                    'stock_a': RecommendationType.STOCK_A,
                    'stock_b': RecommendationType.STOCK_B,
                    'stock_h': RecommendationType.STOCK_H,
                    'stock_us': RecommendationType.STOCK_US,
                    'stock_hk': RecommendationType.STOCK_HK,
                    'crypto': RecommendationType.CRYPTO,
                    'fund': RecommendationType.FUND,
                    'bond': RecommendationType.BOND,
                    'index': RecommendationType.INDEX,
                    'futures': RecommendationType.FUTURES,
                    'forex': RecommendationType.FOREX,
                    'option': RecommendationType.OPTION,
                    'warrant': RecommendationType.WARRANT,
                    'commodity': RecommendationType.COMMODITY
                }
                recommendation_type = asset_type_to_recommendation_type.get(asset_type_str, RecommendationType.STOCK_A)

                # 确保tags、categories、keywords中没有None或空字符串
                tags = [str(v) for v in [sector, industry, market] if v and v != '未知']
                categories = [str(v) for v in [market, sector] if v and v != '未知']
                keywords = [str(v) for v in [asset_name, asset_code, industry] if v and v != '未知']

                item = ContentItem(
                    item_id=f"{asset_type_str}_{asset_code}",
                    item_type=recommendation_type,
                    title=f"{asset_name} ({asset_code})" if asset_name else asset_code,
                    description=f"行业: {industry} | 板块: {sector}",
                    tags=tags,
                    categories=categories,
                    keywords=keywords,
                    metadata={
                        'code': asset_code,
                        'name': asset_name,
                        'market': market,
                        'sector': sector,
                        'industry': industry,
                        'asset_type': recommendation_type
                    }
                )

                self.recommendation_engine.add_content_item(item)
                count += 1

                # 限制数量避免过多
                if count >= 1000:
                    break

            return count

        except Exception as e:
            logger.error(f"加载资产内容项失败: {e}")
            return 0

    def _reload_asset_content_items(self, asset_type):
        """重新加载特定资产类型的内容项"""
        try:
            from core.plugin_types import AssetType

            # 将 AssetType 枚举转换为字符串
            if isinstance(asset_type, AssetType):
                asset_type_str = asset_type.value
            else:
                asset_type_str = str(asset_type)

            logger.info(f"重新加载资产内容项，资产类型: {asset_type_str}")

            # 清空推荐引擎中的现有内容项
            if self.recommendation_engine:
                # 只删除匹配该资产类型的内容项
                items_to_remove = []
                for item_id, item in self.recommendation_engine.content_items.items():
                    if item_id.startswith(asset_type_str):
                        items_to_remove.append(item_id)
                
                for item_id in items_to_remove:
                    del self.recommendation_engine.content_items[item_id]
                
                logger.info(f"删除了 {len(items_to_remove)} 个旧的 {asset_type_str} 内容项")

            # 重新加载该资产类型的内容项
            count = self._load_stock_content_items(asset_type)
            logger.info(f"重新加载了 {count} 个 {asset_type_str} 内容项")

        except Exception as e:
            logger.error(f"重新加载资产内容项失败: {e}")

    def _load_strategy_content_items(self) -> int:
        """加载策略内容项（从真实系统数据）"""
        try:
            from core.services.smart_recommendation_engine import ContentItem, RecommendationType
            from core.containers import get_service_container

            # 从服务容器获取策略服务
            container = get_service_container()
            strategy_service = None

            try:
                # 尝试通过类型解析服务
                from core.services.strategy_service import StrategyService
                strategy_service = container.try_resolve(StrategyService)
                if strategy_service:
                    logger.info("成功从服务容器获取StrategyService")
            except Exception as e:
                logger.warning(f"无法从服务容器获取StrategyService: {e}")

            count = 0

            # 尝试获取真实的策略数据
            if strategy_service:
                try:
                    # 获取所有策略配置
                    strategy_configs = strategy_service.get_all_strategy_configs()
                    logger.info(f"从StrategyService获取到 {len(strategy_configs)} 个策略配置")

                    # 获取所有策略模板
                    strategy_templates = strategy_service.get_all_templates()
                    logger.info(f"从StrategyService获取到 {len(strategy_templates)} 个策略模板")

                    # 添加策略配置
                    for config in strategy_configs:
                        try:
                            # 从metadata中获取描述和标签
                            name = config.metadata.get('name', config.strategy_id)
                            description = config.metadata.get('description', f"策略类型: {config.plugin_type}")
                            tags = config.tags or [config.plugin_type]
                            categories = config.metadata.get('categories', ['交易策略'])
                            keywords = [name, config.strategy_id, config.plugin_type]

                            item = ContentItem(
                                item_id=f"strategy_config_{config.strategy_id}",
                                item_type=RecommendationType.STRATEGY,
                                title=name,
                                description=description,
                                tags=tags,
                                categories=categories,
                                keywords=keywords,
                                metadata={
                                    'strategy_id': config.strategy_id,
                                    'plugin_type': config.plugin_type,
                                    'enabled': config.enabled,
                                    'source': 'strategy_config'
                                }
                            )

                            self.recommendation_engine.add_content_item(item)
                            count += 1
                        except Exception as e:
                            logger.error(f"添加策略配置 {config.strategy_id} 失败: {e}")
                            continue

                    # 添加策略模板
                    for template in strategy_templates:
                        try:
                            name = template.name
                            description = template.description
                            tags = template.tags or [template.category]
                            categories = [template.category]
                            keywords = [name, template.template_id, template.plugin_type]

                            item = ContentItem(
                                item_id=f"strategy_template_{template.template_id}",
                                item_type=RecommendationType.STRATEGY,
                                title=name,
                                description=description,
                                tags=tags,
                                categories=categories,
                                keywords=keywords,
                                metadata={
                                    'template_id': template.template_id,
                                    'plugin_type': template.plugin_type,
                                    'category': template.category,
                                    'is_builtin': template.is_builtin,
                                    'source': 'strategy_template'
                                }
                            )

                            self.recommendation_engine.add_content_item(item)
                            count += 1
                        except Exception as e:
                            logger.error(f"添加策略模板 {template.template_id} 失败: {e}")
                            continue

                except Exception as e:
                    logger.error(f"获取策略数据失败: {e}")
                    import traceback
                    logger.error(traceback.format_exc())

            # 如果无法获取真实数据，返回0
            if count == 0:
                logger.warning("无法加载任何策略数据")

            return count

        except Exception as e:
            logger.error(f"加载策略内容项失败: {e}")
            import traceback
            logger.error(traceback.format_exc())
            return 0

    def _load_indicator_content_items(self) -> int:
        """加载指标内容项（从真实系统数据）"""
        try:
            from core.services.smart_recommendation_engine import ContentItem, RecommendationType
            from core.containers import get_service_container

            # 从服务容器获取指标服务
            container = get_service_container()
            indicator_service = None

            try:
                # 尝试通过类型解析服务
                from core.services.enhanced_indicator_service import EnhancedIndicatorService
                indicator_service = container.try_resolve(EnhancedIndicatorService)
                if indicator_service:
                    logger.info("成功从服务容器获取EnhancedIndicatorService")
            except Exception as e:
                logger.warning(f"无法从服务容器获取EnhancedIndicatorService: {e}")

            count = 0

            # 尝试获取真实的指标数据
            if indicator_service:
                try:
                    # 获取所有指标
                    indicators = indicator_service.get_all_indicators()
                    logger.info(f"从IndicatorService获取到 {len(indicators)} 个指标")

                    # 添加指标
                    for indicator in indicators:
                        try:
                            name = indicator.get('display_name', indicator.get('name', 'Unknown'))
                            description = indicator.get('description', '技术指标')
                            tags = indicator.get('tags', [])
                            categories = indicator.get('categories', ['技术指标'])
                            keywords = [name, indicator.get('name', '')]

                            item = ContentItem(
                                item_id=f"indicator_{indicator['name']}",
                                item_type=RecommendationType.INDICATOR,
                                title=name,
                                description=description,
                                tags=tags,
                                categories=categories,
                                keywords=keywords,
                                metadata={
                                    'indicator_name': indicator['name'],
                                    'category': indicator.get('category', ''),
                                    'is_builtin': indicator.get('is_builtin', False),
                                    'source': 'indicator_service'
                                }
                            )

                            self.recommendation_engine.add_content_item(item)
                            count += 1
                        except Exception as e:
                            logger.error(f"添加指标 {indicator.get('name', 'Unknown')} 失败: {e}")
                            continue

                except Exception as e:
                    logger.error(f"获取指标数据失败: {e}")
                    import traceback
                    logger.error(traceback.format_exc())

            # 如果无法获取真实数据，返回0
            if count == 0:
                logger.warning("无法加载任何指标数据")

            return count

        except Exception as e:
            logger.error(f"加载指标内容项失败: {e}")
            import traceback
            logger.error(traceback.format_exc())
            return 0

    def _create_user_profile(self):
        """创建用户画像"""
        try:
            from core.services.smart_recommendation_engine import UserProfile

            user_id = self._get_current_user_id()

            if user_id not in self.recommendation_engine.user_profiles:
                profile = UserProfile(
                    user_id=user_id,
                    registration_date=datetime.now(),
                    last_active=datetime.now(),
                    activity_level="medium",
                    risk_tolerance="medium",
                    investment_horizon="medium"
                )
                self.recommendation_engine.user_profiles[user_id] = profile
                
                # 保存到数据库
                if self.recommendation_engine.database_service:
                    profile_data = {
                        'user_id': user_id,
                        'risk_tolerance': 'medium',
                        'investment_horizon': 'medium',
                        'investment_style': 'balanced',
                        'preferred_industries': [],
                        'excluded_industries': [],
                        'max_position_size': 1.0,
                        'min_market_cap': 0,
                        'max_pe_ratio': 100.0,
                        'max_pb_ratio': 10.0,
                        'max_volatility': 1.0,
                        'preferred_stock_count': 10,
                        'rebalance_frequency': 'monthly',
                        'custom_constraints': {},
                        'performance_history': {},
                        'feedback_data': {}
                    }
                    self.recommendation_engine.database_service.save_user_profile(profile_data)
                
                logger.info(f"创建用户画像: {user_id}")

        except Exception as e:
            logger.error(f"创建用户画像失败: {e}")


    def _format_engine_recommendations(self, recommendations: List) -> List[Dict[str, Any]]:
        """将引擎推荐转换为显示格式"""
        formatted = []

        logger.info(f"开始格式化 {len(recommendations)} 个推荐")

        for idx, rec in enumerate(recommendations):
            try:
                # 获取推荐类型的值
                rec_type_value = rec.item_type.value if hasattr(rec.item_type, 'value') else str(rec.item_type)

                # 映射推荐类型
                # 资产类型（stock, stock_a, stock_b, crypto, fund, bond等）都映射为 'asset'
                # 传统推荐类型（strategy, indicator）保持不变
                asset_types = [
                    'stock', 'stock_a', 'stock_b', 'stock_h', 'stock_us', 'stock_hk',
                    'crypto', 'fund', 'bond', 'index', 'futures', 'forex',
                    'option', 'warrant', 'commodity', 'sector', 'industry_sector',
                    'concept_sector', 'style_sector', 'theme_sector', 'macro'
                ]

                if rec_type_value in asset_types:
                    rec_type = 'asset'
                elif rec_type_value == 'strategy':
                    rec_type = 'strategy'
                elif rec_type_value == 'indicator':
                    rec_type = 'indicator'
                else:
                    rec_type = 'unknown'

                # 确保所有字段都有有效值
                formatted_rec = {
                    "id": rec.item_id,
                    "type": rec_type,
                    "title": rec.title or f"推荐项 {idx+1}",
                    "description": rec.description or rec.explanation or "暂无描述",
                    "score": rec.score * 10,  # 转换为0-10分
                    "reason": rec.explanation or "系统推荐",
                    "confidence": rec.confidence,
                    "metadata": rec.metadata if hasattr(rec, 'metadata') else {}
                }

                formatted.append(formatted_rec)

            except Exception as e:
                logger.error(f"格式化第 {idx} 个推荐失败: {e}")
                continue

        logger.info(f"成功格式化 {len(formatted)} 个推荐")
        return formatted

    def _get_real_behavior_data(self):
        """真实引擎统计；未统计维度不填演示值。"""
        try:
            if not self.recommendation_engine: return None
            stats=self.recommendation_engine.get_recommendation_stats()
            if not isinstance(stats,dict): return None
            def count(k):
                v=stats.get(k)
                if isinstance(v,bool) or not isinstance(v,(int,float)): return None
                v=float(v); return v if math.isfinite(v) and v>=0 else None
            usage={}; scale={}
            for label,key in [('推荐总数','total_recommendations'),('缓存命中','cache_hits'),('缓存未命中','cache_misses')]:
                if count(key) is not None: usage[label]=count(key)
            for label,key in [('用户总数','total_users'),('内容项总数','total_items'),('交互总数','total_interactions')]:
                if count(key) is not None: scale[label]=count(key)
            eff={}; hits,misses=count('cache_hits'),count('cache_misses')
            if hits is not None and misses is not None and hits+misses>0: eff['缓存命中率']=hits/(hits+misses)
            out={'usage_frequency':usage,'preferences':scale,'recommendation_effectiveness':eff}
            if isinstance(stats.get('time_distribution'),(dict,list,tuple)): out['time_distribution']=stats['time_distribution']
            return out
        except Exception as e:
            logger.error(f'获取行为数据失败: {e}'); return None

    def _show_empty_state(self, message: str = ""):
        """显示空状态"""
        logger.info(f"显示空状态: {message}")
        # 清空所有推荐卡片
        for layout in [self.stock_cards_layout, self.strategy_cards_layout,
                       self.indicator_cards_layout]:
            while layout.count():
                child = layout.takeAt(0)
                if child.widget():
                    child.widget().deleteLater()

    def _show_empty_state_for_layout(self, layout, message: str = ""):
        """在指定布局中显示空状态提示"""
        logger.info(f"在布局中显示空状态: {message}")
        
        # 清空布局中的所有卡片
        while layout.count():
            child = layout.takeAt(0)
            if child.widget():
                child.widget().deleteLater()
        
        # 添加空状态提示标签
        from PyQt5.QtWidgets import QLabel
        from PyQt5.QtCore import Qt
        
        empty_label = QLabel(message)
        empty_label.setAlignment(Qt.AlignCenter)
        empty_label.setStyleSheet("""
            QLabel {
                color: #7f8c8d;
                font-size: 14px;
                padding: 20px;
                background-color: #f8f9fa;
                border-radius: 8px;
                border: 1px solid #e9ecef;
            }
        """)
        layout.addWidget(empty_label)

    def _display_recommendations_by_type(self, recommendations: List[Dict[str, Any]]):
        """按类型显示推荐"""
        logger.info(f"开始按类型显示 {len(recommendations)} 个推荐")

        # 按类型分组
        recommendations_by_type = {}
        for rec in recommendations:
            rec_type = rec.get('type', 'unknown')
            if rec_type not in recommendations_by_type:
                recommendations_by_type[rec_type] = []
            recommendations_by_type[rec_type].append(rec)

        logger.info(f"推荐类型分布: {[(k, len(v)) for k, v in recommendations_by_type.items()]}")

        # 类型到布局的映射
        type_layout_map = {
            'asset': self.stock_cards_layout,
            'strategy': self.strategy_cards_layout,
            'indicator': self.indicator_cards_layout
        }

        # 类型名称映射
        type_name_map = {
            'asset': '资产',
            'strategy': '策略',
            'indicator': '指标'
        }

        # 按类型显示推荐
        for rec_type, layout in type_layout_map.items():
            try:
                recs = recommendations_by_type.get(rec_type, [])
                type_name = type_name_map.get(rec_type, rec_type)
                
                if recs:
                    logger.info(f"显示 {len(recs)} 个{type_name}推荐")
                    self._display_recommendation_cards(recs, layout)
                    logger.info(f"{type_name}推荐显示成功")
                else:
                    # 没有推荐时显示提示
                    logger.info(f"{type_name}推荐为空，显示空状态提示")
                    self._show_empty_state_for_layout(layout, f"暂无{type_name}推荐")
            except Exception as e:
                type_name = type_name_map.get(rec_type, rec_type)
                logger.error(f"❌ 显示{type_name}推荐失败: {e}")
                import traceback
                logger.error(traceback.format_exc())

        logger.info("推荐卡片显示完成")

    def _display_recommendation_cards(self, recommendations: List[Dict[str, Any]], layout):
        """显示推荐卡片（支持Grid和VBox布局）"""
        try:
            from PyQt5.QtWidgets import QGridLayout, QVBoxLayout

            logger.info(f"开始在布局中显示 {len(recommendations)} 个推荐卡片")

            # 检查布局对象的有效性
            if layout is None:
                logger.error("❌ 布局对象为 None，无法显示推荐卡片")
                return

            # 清空现有卡片
            cleared_count = 0
            try:
                while layout.count():
                    child = layout.takeAt(0)
                    if child.widget():
                        child.widget().deleteLater()
                        cleared_count += 1
                logger.info(f"清空了 {cleared_count} 个旧卡片")
            except Exception as clear_error:
                logger.error(f"❌ 清空布局时出错: {clear_error}")
                import traceback
                logger.error(traceback.format_exc())
                return

            # 添加新卡片
            added_count = 0
            is_grid_layout = isinstance(layout, QGridLayout)
            columns = 4  # 一行4个

            for idx, rec in enumerate(recommendations):
                try:
                    logger.debug(f"准备创建第 {idx+1}/{len(recommendations)} 个推荐卡片: {rec.get('title', 'Unknown')}")
                    
                    card = RecommendationCard(rec)
                    card.card_clicked.connect(self._on_recommendation_clicked)
                    card.action_clicked.connect(self._on_recommendation_action)

                    # 根据布局类型添加卡片
                    if is_grid_layout:
                        row = idx // columns
                        col = idx % columns
                        layout.addWidget(card, row, col)
                        logger.debug(f"卡片 {idx+1} 已添加到网格布局位置 ({row}, {col})")
                    else:
                        layout.addWidget(card)
                        logger.debug(f"卡片 {idx+1} 已添加到垂直布局")

                    added_count += 1
                    logger.debug(f"成功添加卡片 {idx+1}: {rec.get('title', 'Unknown')}")
                except Exception as card_error:
                    logger.error(f"❌ 创建第 {idx} 个推荐卡片失败: {card_error}")
                    logger.error(f"推荐数据: {rec}")
                    import traceback
                    logger.error(traceback.format_exc())
                    continue

            # 只对VBox布局添加弹性空间
            if isinstance(layout, QVBoxLayout):
                layout.addStretch()

            logger.info(f"成功添加 {added_count}/{len(recommendations)} 个推荐卡片到{'网格' if is_grid_layout else '垂直'}布局")

        except Exception as e:
            logger.error(f"❌ 显示推荐卡片失败: {e}")
            import traceback
            logger.error(traceback.format_exc())

    # Mock函数已删除 - 使用 _get_real_behavior_data() 获取真实数据

    def _update_feedback_stats(self):
        """SQL 聚合反馈统计；无样本/失败显示未评估。"""
        try:
            if self._database_service is None:
                from core.containers import get_service_container
                self._database_service=get_service_container().get_service('DatabaseService')
            if self._database_service is None:
                self.feedback_data_source_label.setText('数据来源: 数据库不可用（未评估）')
                self._use_default_feedback_stats(); return False
            sql="""SELECT COUNT(*) AS total_feedback,
              COALESCE(SUM(CASE WHEN rating>=4 THEN 1 ELSE 0 END),0) AS positive_feedback,
              COALESCE(SUM(CASE WHEN rating<=2 THEN 1 ELSE 0 END),0) AS negative_feedback,
              AVG(CASE WHEN rating>0 THEN rating END) AS average_rating,
              COALESCE(SUM(CASE WHEN rating>0 THEN 1 ELSE 0 END),0) AS rating_count
              FROM user_feedback WHERE user_id=?"""
            rows=self._database_service.fetch_all(sql,[self._get_current_user_id()],pool_name='factorweave_system_sqlite')
            if not isinstance(rows,list) or len(rows)!=1 or not isinstance(rows[0],dict): raise ValueError('反馈统计结果异常')
            row=rows[0]
            def nn(k):
                v=row.get(k)
                if isinstance(v,bool) or not isinstance(v,(int,float)): raise ValueError(k)
                v=float(v)
                if not math.isfinite(v) or v<0 or v!=int(v): raise ValueError(k)
                return int(v)
            total,positive,negative,rc=nn('total_feedback'),nn('positive_feedback'),nn('negative_feedback'),nn('rating_count')
            if positive+negative>total or rc>total: raise ValueError('反馈计数不一致')
            avg=row.get('average_rating')
            if rc==0: avg=None
            elif isinstance(avg,bool) or not isinstance(avg,(int,float)) or not math.isfinite(float(avg)) or not 0<float(avg)<=5: raise ValueError('平均评分异常')
            else: avg=float(avg)
            data={'total_feedback':total,'positive_feedback':positive,'negative_feedback':negative,
                  'average_rating':avg,'accuracy_rate':None,
                  'satisfaction_rate':positive/total if total else None}
            for k,v in data.items():
                label=self.feedback_stats.get(k)
                if label is None: continue
                label.setText('--' if v is None else f'{v:.1%}' if k=='satisfaction_rate' else f'{v:.1f}' if k=='average_rating' else str(v))
            self.feedback_data_source_label.setText('数据来源: 数据库（实时）' if total else '数据来源: 数据库（暂无数据）')
            return True
        except Exception as e:
            logger.error(f'更新反馈统计失败: {e}')
            if hasattr(self,'feedback_data_source_label'): self.feedback_data_source_label.setText('数据来源: 查询失败（未评估）')
            self._use_default_feedback_stats(); return False
    def _use_default_feedback_stats(self):
        for label in getattr(self,'feedback_stats',{}).values(): label.setText('--')

    def _on_count_changed(self, count: int):
        """推荐数量变更"""
        self.max_recommendations = count
        logger.debug(f"推荐数量已调整为: {count}")

    def _on_frequency_changed(self, frequency: str):
        """更新频率变更"""
        frequency_map = {
            "15分钟": 15,
            "30分钟": 30,
            "1小时": 60,
            "2小时": 120,
            "手动": 0
        }

        interval = frequency_map.get(frequency, 30)
        self.update_interval = interval

        if interval > 0:
            # 确保定时器已创建
            if self.update_timer is None:
                self._create_update_timer()
            self.update_timer.setInterval(interval * 60 * 1000)
            self.update_timer.start()
        else:
            if self.update_timer is not None:
                self.update_timer.stop()

        logger.debug(f"推荐更新频率已调整为: {frequency}")

    def _filter_recommendations(self):
        """过滤推荐"""
        filter_type = self.type_filter_combo.currentText()
        logger.debug(f"推荐过滤类型: {filter_type}")
        # 实现推荐过滤逻辑

    def _on_preference_changed(self, key: str, value: int):
        """偏好设置变更"""
        if key in self.preference_sliders:
            _, value_label = self.preference_sliders[key]
            value_label.setText(f"{value}%")

        self.user_preferences[key]=value/100.0
        self.preferences_updated.emit(dict(self.user_preferences))
        return self._save_persistent_data()

    @staticmethod
    def _persisted_float(value,default):
        if isinstance(value,bool): return default
        try: v=float(value)
        except (TypeError,ValueError): return default
        return v if math.isfinite(v) and 0<=v<=1 else default
    @staticmethod
    def _persisted_bool(value,default=True):
        if isinstance(value,bool): return value
        if isinstance(value,str):
            if value.strip().lower() in ('true','1'): return True
            if value.strip().lower() in ('false','0'): return False
        return default
    def _apply_loaded_settings_to_controls(self):
        prefs=self.user_preferences if isinstance(self.user_preferences,dict) else {}
        for key,(slider,label) in getattr(self,'preference_sliders',{}).items():
            v=self._persisted_float(prefs.get(key),.5); slider.blockSignals(True); slider.setValue(round(v*100)); slider.blockSignals(False); label.setText(f'{round(v*100)}%')
        defaults={'collaborative_weight':.4,'content_weight':.3,'behavior_weight':.2,'popularity_weight':.1}
        for key,(slider,label) in getattr(self,'algorithm_weights',{}).items():
            v=self._persisted_float(prefs.get('algorithm.'+key),defaults.get(key,0)); slider.blockSignals(True); slider.setValue(round(v*100)); slider.blockSignals(False); label.setText(f'{v:.1f}')
        defaults={'min_score_threshold':0,'similarity_threshold':.1,'freshness_weight':.5,'diversity_weight':.5}
        for key,(slider,label) in getattr(self,'filter_options',{}).items():
            v=self._persisted_float(prefs.get('filter.'+key),defaults.get(key,.5)); slider.blockSignals(True); slider.setValue(round(v*100)); slider.blockSignals(False); label.setText(f'{v:.2f}')
            if key=='similarity_threshold' and self.recommendation_engine is not None: self.recommendation_engine.similarity_threshold=v
        for key,box in getattr(self,'personalization_options',{}).items():
            box.blockSignals(True); box.setChecked(self._persisted_bool(prefs.get('personalization.'+key),True)); box.blockSignals(False)
    def _on_algorithm_weight_changed(self,key,value):
        v=value/100
        if key in getattr(self,'algorithm_weights',{}): self.algorithm_weights[key][1].setText(f'{v:.1f}')
        self.user_preferences['algorithm.'+key]=v; logger.warning(f'算法权重 {key} 未接入推荐引擎，仅保存设置')
        return self._save_persistent_data()
    def _on_filter_changed(self,key,value):
        v=value/100
        if key in getattr(self,'filter_options',{}): self.filter_options[key][1].setText(f'{v:.2f}')
        self.user_preferences['filter.'+key]=v
        if key=='similarity_threshold' and self.recommendation_engine is not None: self.recommendation_engine.similarity_threshold=v
        elif key!='similarity_threshold': logger.warning(f'过滤设置 {key} 未接入推荐引擎，仅保存设置')
        self.preferences_updated.emit(dict(self.user_preferences)); return self._save_persistent_data()
    def _on_personalization_changed(self,key,checked):
        self.user_preferences['personalization.'+key]=bool(checked); logger.warning(f'个性化设置 {key} 未接入推荐引擎，仅保存设置')
        return self._save_persistent_data()
    @staticmethod
    def _feedback_category(row):
        r=row.get('rating')
        if isinstance(r,bool) or not isinstance(r,(int,float)): return '未知'
        return '正面' if r>=4 else '负面' if r<=2 else '中性' if r==3 else '未知'
    @staticmethod
    def _feedback_rec_category(row):
        raw=str(row.get('recommendation_type') or row.get('type') or '').lower(); rid=str(row.get('recommendation_id') or '').lower()
        if raw in ('stock','asset') or rid.startswith('stock_'): return '股票'
        if raw=='strategy' or rid.startswith('strategy_'): return '策略'
        if raw=='indicator' or rid.startswith('indicator_'): return '指标'
        return '未知'
    def _filtered_feedback_rows(self):
        rows=[r for r in getattr(self,'feedback_history',[]) if isinstance(r,dict)][-1000:]
        tf=self.feedback_type_filter.currentText() if hasattr(self,'feedback_type_filter') else '全部'
        rf=self.feedback_rec_type_filter.currentText() if hasattr(self,'feedback_rec_type_filter') else '全部'
        return [r for r in rows if (tf=='全部' or self._feedback_category(r)==tf) and (rf=='全部' or self._feedback_rec_category(r)==rf)]
    def _refresh_feedback_table(self):
        if not hasattr(self,'feedback_table'): return False
        rows=self._filtered_feedback_rows(); self.feedback_table.setRowCount(len(rows))
        for i,row in enumerate(rows):
            ts=row.get('timestamp','')
            if hasattr(ts,'isoformat'): ts=ts.isoformat(sep=' ',timespec='seconds')
            vals=[ts,row.get('recommendation_id',''),row.get('feedback_type',''),row.get('rating',''),row.get('comment',''),'已保存' if row.get('id') is not None else '本地']
            for j,v in enumerate(vals): self.feedback_table.setItem(i,j,QTableWidgetItem(str(v)))
        return True

    def _on_recommendation_clicked(self, recommendation_data: Dict[str, Any]):
        """
        推荐卡片点击处理（点击卡片主体区域）
        
        此方法处理用户点击推荐卡片主体区域的事件，根据推荐类型执行不同的操作：
        1. 股票推荐（type='stock'）：联动到主界面选择该股票
        2. 策略推荐（type='strategy'）：显示策略详情对话框
        3. 指标推荐（type='indicator'）：显示指标详情对话框
        4. 其他类型：显示通用详情对话框
        
        处理流程：
        1. 获取推荐类型和 ID
        2. 根据推荐类型执行相应的操作
        3. 发送推荐选择信号，通知其他组件
        
        注意：此方法会记录日志，方便调试和追踪
        """
        try:
            # 步骤 1: 获取推荐信息
            # 获取推荐类型、ID 和标题
            rec_type = recommendation_data.get('type', 'unknown')
            rec_id = recommendation_data.get('id', '')
            title = recommendation_data.get('title', 'Unknown')

            logger.info(f"选择推荐: {title}, 类型: {rec_type}, ID: {rec_id}")

            # 步骤 2: 根据推荐类型执行不同操作
            # 使用条件判断，根据推荐类型执行相应的操作
            if rec_type == 'stock' and rec_id.startswith('stock_'):
                # 股票推荐：联动到主界面选择该股票
                # 从推荐 ID 中提取股票代码，并发送股票选择事件
                stock_code = rec_id.replace('stock_', '')
                self._select_stock_in_main_panel(stock_code)
            elif rec_type == 'strategy':
                # 策略推荐：显示策略详情
                # 创建对话框显示策略的详细信息
                self._show_recommendation_detail(recommendation_data)
            elif rec_type == 'indicator':
                # 指标推荐：显示指标详情
                # 创建对话框显示指标的详细信息
                self._show_recommendation_detail(recommendation_data)
            else:
                # 其他类型：显示通用详情
                # 对于未知类型的推荐，显示通用的详情对话框
                self._show_recommendation_detail(recommendation_data)

            # 步骤 3: 发送推荐选择信号
            # 通知其他组件用户选择了该推荐
            self.recommendation_selected.emit(recommendation_data)

        except Exception as e:
            logger.error(f"处理推荐点击失败: {e}")
            import traceback
            logger.error(traceback.format_exc())

    def _on_recommendation_action(self, action: str, recommendation_data: Dict[str, Any]):
        """推荐操作处理"""
        if action == "view_detail":
            # 显示推荐详情
            self._show_recommendation_detail(recommendation_data)

        logger.info(f"推荐操作: {action}, 内容: {recommendation_data.get('title', 'Unknown')}")

    def _select_stock_in_main_panel(self, stock_code: str):
        """在主面板选择股票"""
        try:
            from core.events import StockSelectedEvent, get_event_bus
            from PyQt5.QtWidgets import QMessageBox

            # 发布股票选择事件，触发主界面联动
            event_bus = get_event_bus()
            event = StockSelectedEvent(
                stock_code=stock_code,
                source="smart_recommendation_panel"
            )
            event_bus.publish(event)

            logger.info(f"已发送股票选择事件: {stock_code}")

        except Exception as e:
            logger.error(f"选择股票失败: {e}")
            import traceback
            logger.error(traceback.format_exc())

    def _show_recommendation_detail(self, recommendation_data: Dict[str, Any]):
        """
        显示推荐详情
        
        此方法创建一个对话框，显示推荐的详细信息，包括：
        1. 推荐标题
        2. 推荐类型和评分
        3. 推荐描述
        4. 推荐理由
        5. 推荐元数据（如果有）
        
        对话框特点：
        - 使用模态对话框，用户必须关闭后才能继续操作
        - 包含确定按钮，用户确认后关闭对话框
        - 自动调整大小，确保内容完整显示
        
        注意：此方法会记录日志，方便调试和追踪
        """
        try:
            from PyQt5.QtWidgets import QDialog, QVBoxLayout, QLabel, QTextEdit, QPushButton, QDialogButtonBox

            # 步骤 1: 创建对话框
            dialog = QDialog(self)
            dialog.setWindowTitle(f"推荐详情 - {recommendation_data.get('title', '未知')}")
            dialog.setMinimumSize(500, 400)

            layout = QVBoxLayout(dialog)

            # 步骤 2: 添加标题
            # 显示推荐的标题，使用大号粗体字体
            title_label = QLabel(recommendation_data.get('title', '未知推荐'))
            title_label.setFont(QFont("Arial", 14, QFont.Bold))
            layout.addWidget(title_label)

            # 步骤 3: 添加类型和评分信息
            # 显示推荐类型、评分和未校准评分
            info_label = QLabel(
                f"类型: {recommendation_data.get('type', 'unknown').upper()} | "
                f"评分: {recommendation_data.get('score') if recommendation_data.get('score') is not None else 'N/A'} | "
                f"未校准评分: {recommendation_data.get('agreement_score') if recommendation_data.get('agreement_score') is not None else 'N/A'}"
            )
            info_label.setFont(QFont("Arial", 10))
            layout.addWidget(info_label)

            # 步骤 4: 添加描述
            # 显示推荐的详细描述
            desc_label = QLabel("描述:")
            desc_label.setFont(QFont("Arial", 11, QFont.Bold))
            layout.addWidget(desc_label)

            desc_text = QTextEdit()
            desc_text.setPlainText(recommendation_data.get('description', '暂无描述'))
            desc_text.setReadOnly(True)
            desc_text.setMaximumHeight(60)
            layout.addWidget(desc_text)

            # 步骤 5: 添加推荐理由
            # 显示推荐的理由或依据
            reason_label = QLabel("推荐理由:")
            reason_label.setFont(QFont("Arial", 11, QFont.Bold))
            layout.addWidget(reason_label)

            reason_text = QTextEdit()
            reason_text.setPlainText(recommendation_data.get('reason', '系统推荐'))
            reason_text.setReadOnly(True)
            desc_text.setMaximumHeight(80)
            layout.addWidget(reason_text)

            # 步骤 6: 添加元数据（如果有）
            # 显示推荐的额外信息，如股票代码、策略参数等
            metadata = recommendation_data.get('metadata', {})
            if metadata:
                meta_label = QLabel("详细信息:")
                meta_label.setFont(QFont("Arial", 11, QFont.Bold))
                layout.addWidget(meta_label)

                meta_text = QTextEdit()
                meta_str = "\n".join([f"{k}: {v}" for k, v in metadata.items()])
                meta_text.setPlainText(meta_str)
                meta_text.setReadOnly(True)
                meta_text.setMaximumHeight(100)
                layout.addWidget(meta_text)

            # 步骤 7: 添加按钮
            # 添加确定按钮，用户确认后关闭对话框
            button_box = QDialogButtonBox(QDialogButtonBox.Ok)
            button_box.accepted.connect(dialog.accept)
            layout.addWidget(button_box)

            # 步骤 8: 显示对话框
            # 记录日志并显示对话框
            logger.info(f"显示推荐详情: {recommendation_data.get('title', 'Unknown')}")
            dialog.exec_()

        except Exception as e:
            logger.error(f"显示推荐详情失败: {e}")
            import traceback
            logger.error(traceback.format_exc())

    def _refresh_recommendations(self):
        """刷新推荐"""
        try:
            logger.info("刷新推荐内容")
            self._load_initial_recommendations()

        except Exception as e:
            logger.error(f"刷新推荐失败: {e}")

    def _update_recommendations(self):
        """
        定时更新推荐
        
        此方法由定时器定期调用，用于更新推荐内容。
        更新频率由 self.update_interval 控制（默认为 30 分钟）。
        
        更新流程：
        1. 获取当前用户 ID
        2. 调用推荐引擎获取新的推荐
        3. 更新 UI 显示
        
        注意：此方法只在推荐引擎可用时才会执行
        """
        if self.recommendation_engine:
            logger.debug("定时更新推荐内容")
            try:
                # 步骤 1: 获取当前用户 ID
                # 用户 ID 用于个性化推荐
                user_id = self._get_current_user_id()
                
                # 步骤 2: 异步获取推荐
                # 调用推荐引擎获取新的推荐内容
                self._load_initial_recommendations()
            except Exception as e:
                logger.error(f"定时更新推荐失败: {e}")

    def _train_recommendation_model(self):
        """训练推荐模型(迭代128: 后台QThread,主线程不阻塞)"""
        if not self.model_trainer:
            return
        _w = getattr(self, '_train_worker', None)
        if _w is not None and _w.isRunning():
            logger.warning("推荐模型训练已在进行,不重复启动"); return
        from PyQt5.QtCore import QThread, pyqtSignal
        panel = self
        class _TrainWorker(QThread):
            done = pyqtSignal(object)
            failed = pyqtSignal(str)
            def run(self):
                try:
                    user_id = panel._get_current_user_id()
                    behavior_data = panel._get_real_behavior_data()
                    if not behavior_data:
                        self.failed.emit('没有可用的训练数据'); return
                    job = panel.model_trainer.train(user_id, behavior_data)
                    if not job:
                        self.failed.emit('推荐模型训练未启动(无job)'); return
                    self.done.emit(job)
                except Exception as e:
                    self.failed.emit(str(e))
        self._train_worker = _TrainWorker(self)
        self.train_model_btn.setEnabled(False)
        def _finish(*_a):
            self.train_model_btn.setEnabled(True)
        self._train_worker.done.connect(lambda job: (logger.info(f"推荐模型训练完成 job={job}"), _finish()))
        self._train_worker.failed.connect(lambda msg: (logger.error(f"训练推荐模型失败: {msg}"), _finish()))
        self._train_worker.start()

    def _load_persistent_data(self):
        """
        加载持久化数据（从数据库）
        
        此方法从数据库中加载用户的持久化数据，包括：
        1. 用户偏好设置（如技术分析偏好、基本面偏好等）
        2. 用户反馈历史（如对推荐的评分、评论等）
        
        数据存储在以下数据库表中：
        - user_preferences: 存储用户偏好设置
        - user_feedback: 存储用户反馈历史
        
        注意：如果数据库服务不可用，此方法会返回并使用默认值
        """
        try:
            # 步骤 1: 获取数据库服务
            # 数据库服务是延迟初始化的，所以需要在这里检查并获取
            if self._database_service is None:
                from core.containers import get_service_container
                container = get_service_container()
                self._database_service = container.get_service('DatabaseService')
            
            # 检查数据库服务是否可用
            if self._database_service is None:
                logger.warning("数据库服务不可用，无法加载持久化数据")
                return False
            
            # 步骤 2: 跳过表创建（已在 DatabaseService 中创建）
            # user_preferences 和 user_feedback 表现在由 DatabaseService 统一管理
            # 不再需要在此处创建表
            
            # 步骤 3: 加载用户偏好
            # 用户偏好包括技术分析偏好、基本面偏好等个性化设置
            try:
                # 性能优化：
                # - 使用参数化查询防止 SQL 注入
                # - 只查询需要的字段（preference_key, preference_value），减少数据传输量
                # - 利用 UNIQUE(user_id, preference_key) 索引，快速定位用户的偏好数据
                prefs_sql = "SELECT preference_key, preference_value FROM user_preferences WHERE user_id = ?"
                prefs_result = self._database_service.fetch_all(prefs_sql, [self._get_current_user_id()], pool_name="factorweave_system_sqlite")
                
                if prefs_result:
                    # 将查询结果转换为字典格式，方便后续使用
                    self.user_preferences = {row['preference_key']: row['preference_value'] for row in prefs_result}
                    logger.info(f"用户偏好加载成功: {len(self.user_preferences)} 条记录")
                else:
                    logger.info("用户偏好为空，使用默认值")
            except Exception as e:
                logger.error(f"加载用户偏好失败: {e}")
            
            # 步骤 4: 加载反馈历史
            # 反馈历史包括用户对推荐的评分、评论等
            # 为了性能考虑，只加载最近的 1000 条反馈
            try:
                # 性能优化：
                # - 使用参数化查询防止 SQL 注入
                # - 只查询需要的字段，减少数据传输量
                # - 利用复合索引 (user_id, timestamp) 优化按用户 ID 查询并按时间戳排序的性能
                # - 使用 LIMIT 1000 限制返回的记录数，减少内存占用
                feedback_sql = """
                    SELECT id, recommendation_id, feedback_type, rating, comment, timestamp 
                    FROM user_feedback 
                    WHERE user_id = ? 
                    ORDER BY timestamp DESC 
                    LIMIT 1000
                """
                feedback_result = self._database_service.fetch_all(feedback_sql, [self._get_current_user_id()], pool_name="factorweave_system_sqlite")
                
                if feedback_result:
                    self.feedback_history = feedback_result
                    logger.info(f"反馈历史加载成功: {len(self.feedback_history)} 条记录")
                else:
                    self.feedback_history=[]; logger.info("反馈历史为空")
            except Exception as e:
                logger.error(f"加载反馈历史失败: {e}"); return False
            self._refresh_feedback_table(); return True
        except Exception as e:
            logger.error(f"加载持久化数据失败: {e}"); return False

    def _create_recommendation_tables(self):
        """
        创建推荐相关表
        
        此方法创建智能推荐系统所需的数据库表，包括：
        1. user_preferences: 存储用户偏好设置
        2. user_feedback: 存储用户反馈历史
        
        表结构说明：
        - user_preferences: 存储用户的个性化偏好，如技术分析偏好、基本面偏好等
        - user_feedback: 存储用户对推荐的反馈，如评分、评论等
        
        索引说明：
        - user_preferences: 使用 UNIQUE 约束确保每个用户每个偏好键只有一条记录
        - user_feedback: 使用索引加速按用户 ID 和时间戳的查询
        
        注意：此方法使用 CREATE TABLE IF NOT EXISTS，可以安全地重复调用
        """
        try:
            # 步骤 1: 创建用户偏好表
            # 用户偏好表存储用户的个性化设置，如技术分析偏好、基本面偏好等
            # 使用 UNIQUE 约束确保每个用户每个偏好键只有一条记录
            # 性能优化：
            # - 使用复合索引 (user_id, preference_key) 优化按用户 ID 和偏好键查询的性能
            # - UNIQUE 约束会自动创建索引，提高查询效率
            create_prefs_sql = """
                CREATE TABLE IF NOT EXISTS user_preferences (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id VARCHAR(100) NOT NULL,
                    preference_key VARCHAR(100) NOT NULL,
                    preference_value TEXT NOT NULL,
                    asset_type VARCHAR(50) DEFAULT 'stock_a',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(user_id, preference_key, asset_type)
                )
            """
            self._database_service.execute_query(create_prefs_sql,pool_name='factorweave_system_sqlite')
            
            # 步骤 2: 创建用户反馈表
            # 用户反馈表存储用户对推荐的反馈，如评分、评论等
            # 使用索引加速按用户 ID 和时间戳的查询
            # 性能优化：
            # - 使用复合索引 (user_id, timestamp) 优化按用户 ID 查询并按时间戳排序的查询
            # - 添加 recommendation_id 索引，优化按推荐 ID 查询的性能
            # - 添加 feedback_type 索引，优化按反馈类型查询的性能
            create_feedback_sql = """
                CREATE TABLE IF NOT EXISTS user_feedback (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id VARCHAR(100) NOT NULL,
                    recommendation_id VARCHAR(100) NOT NULL,
                    feedback_type VARCHAR(50) NOT NULL,
                    rating INTEGER NOT NULL,
                    comment TEXT,
                    asset_type VARCHAR(50) DEFAULT 'stock_a',
                    timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """
            self._database_service.execute_query(create_feedback_sql,pool_name='factorweave_system_sqlite')
            for idx in ('idx_user_feedback_user_id_timestamp ON user_feedback(user_id,timestamp)',
                        'idx_user_feedback_recommendation_id ON user_feedback(recommendation_id)',
                        'idx_user_feedback_feedback_type ON user_feedback(feedback_type)',
                        'idx_user_feedback_asset_type ON user_feedback(asset_type)'):
                self._database_service.execute_query('CREATE INDEX IF NOT EXISTS '+idx,pool_name='factorweave_system_sqlite')
            logger.info("推荐相关表创建成功"); return True
        except Exception as e:
            logger.error(f"创建推荐相关表失败: {e}"); return False

    def _save_persistent_data(self):
        """事务化保存；校验/写入失败不删旧数据并返回结构化失败。"""
        result={'success':False,'preferences_saved':0,'feedback_saved':0,'error':None}
        try:
            if self._database_service is None:
                from core.containers import get_service_container
                self._database_service=get_service_container().get_service('DatabaseService')
            if self._database_service is None:
                result['error']='database_unavailable'; return result
            user_id=self._get_current_user_id()
            if not isinstance(user_id,str) or not user_id: raise ValueError('user_id无效')
            if not isinstance(self.user_preferences,dict): raise ValueError('user_preferences格式异常')
            pref_rows=[]
            for k,v in self.user_preferences.items():
                if not isinstance(k,str) or not k: raise ValueError('偏好键无效')
                if isinstance(v,bool): stored='true' if v else 'false'
                elif isinstance(v,(int,float)):
                    if not math.isfinite(float(v)): raise ValueError('偏好值非有限数:'+k)
                    stored=str(v)
                elif isinstance(v,str): stored=v
                else: raise ValueError('偏好值类型不支持:'+k)
                pref_rows.append((user_id,k,stored))
            if not isinstance(self.feedback_history,list): raise ValueError('feedback_history格式异常')
            fb_rows=[]
            for f in self.feedback_history[-1000:]:
                if not isinstance(f,dict): raise ValueError('反馈记录格式异常')
                rid,ft,rating=f.get('recommendation_id'),f.get('feedback_type'),f.get('rating')
                comment=f.get('comment','') or ''; ts=f.get('timestamp',datetime.now())
                if not isinstance(rid,str) or not rid: raise ValueError('recommendation_id无效')
                if not isinstance(ft,str) or not ft: raise ValueError('feedback_type无效')
                if isinstance(rating,bool) or not isinstance(rating,int) or not 0<=rating<=5: raise ValueError('rating无效')
                if not isinstance(comment,str): raise ValueError('comment无效')
                if hasattr(ts,'isoformat'): ts=ts.isoformat(sep=' ',timespec='seconds')
                if not isinstance(ts,str) or not ts: raise ValueError('timestamp无效')
                fb_rows.append((user_id,rid,ft,rating,comment,ts))
            stmts=[('DELETE FROM user_preferences WHERE user_id=?',[(user_id,)]),
                   ('INSERT INTO user_preferences (user_id,preference_key,preference_value) VALUES (?,?,?)',pref_rows),
                   ('DELETE FROM user_feedback WHERE user_id=?',[(user_id,)]),
                   ('INSERT INTO user_feedback (user_id,recommendation_id,feedback_type,rating,comment,timestamp) VALUES (?,?,?,?,?,?)',fb_rows)]
            get_conn=getattr(self._database_service,'get_connection',None)
            if callable(get_conn):
                with get_conn(pool_name='factorweave_system_sqlite') as conn:
                    try:
                        conn.execute('BEGIN IMMEDIATE')
                        for sql,rows in stmts:
                            for params in rows: conn.execute(sql,list(params))
                        conn.commit()
                    except Exception:
                        try: conn.rollback()
                        except Exception as e: logger.error(f'持久化回滚失败:{e}')
                        raise
            else:
                for sql,rows in stmts:
                    for params in rows: self._database_service.execute_query(sql,list(params),pool_name='factorweave_system_sqlite')
            result.update(success=True,preferences_saved=len(pref_rows),feedback_saved=len(fb_rows))
            logger.info(f"持久化数据保存成功:偏好{len(pref_rows)}条,反馈{len(fb_rows)}条"); return result
        except Exception as e:
            result['error']=str(e); logger.error(f'保存持久化数据失败:{e}'); return result
    def _save_settings(self): return self._save_persistent_data()
    def _load_settings(self):
        loaded=self._load_persistent_data()
        if loaded: self._apply_loaded_settings_to_controls(); self._refresh_feedback_table(); self._update_feedback_stats()
        return loaded
    def _reset_settings(self):
        keys={'technical_preference','fundamental_preference','quantitative_preference','risk_management_preference'}
        self.user_preferences={k:v for k,v in self.user_preferences.items() if k not in keys and not str(k).startswith(('algorithm.','filter.','personalization.'))}
        if self.recommendation_engine is not None: self.recommendation_engine.similarity_threshold=.1
        self._apply_loaded_settings_to_controls(); result=self._save_persistent_data()
        self.preferences_updated.emit(dict(self.user_preferences)); return result
    def _export_feedback(self):
        rows=self._filtered_feedback_rows()
        path,_=QFileDialog.getSaveFileName(self,'导出反馈','feedback.csv','CSV Files (*.csv)')
        if not path: return {'success':False,'path':None,'count':0,'error':'cancelled'}
        try:
            with open(path,'w',newline='',encoding='utf-8-sig') as h:
                w=csv.writer(h); w.writerow(['timestamp','recommendation_id','feedback_type','rating','comment','status'])
                for r in rows:
                    ts=r.get('timestamp','')
                    if hasattr(ts,'isoformat'): ts=ts.isoformat(sep=' ',timespec='seconds')
                    w.writerow([ts,r.get('recommendation_id',''),r.get('feedback_type',''),r.get('rating',''),r.get('comment',''),'saved' if r.get('id') is not None else 'local'])
            return {'success':True,'path':path,'count':len(rows),'error':None}
        except Exception as e:
            logger.error(f'导出反馈失败:{e}'); return {'success':False,'path':path,'count':0,'error':str(e)}

    def submit_feedback(self, recommendation_id: str, feedback_type: str, rating: int, comment: str = ""):
        """提交用户反馈"""
        feedback_data = {
            'recommendation_id': recommendation_id,
            'feedback_type': feedback_type,
            'rating': rating,
            'comment': comment,
            'timestamp': datetime.now()
        }

        self.feedback_history.append(feedback_data)
        if len(self.feedback_history) > 1000:
            del self.feedback_history[:-1000]
        self.feedback_submitted.emit(feedback_type, feedback_data)

        logger.info(f"提交反馈: {feedback_type}, 评分: {rating}")
        
        # 通过推荐引擎保存到数据库
        if self.recommendation_engine:
            from core.services.smart_recommendation_engine import UserInteraction
            user_interaction = UserInteraction(
                user_id=self._get_current_user_id(),
                item_id=recommendation_id,
                interaction_type='feedback',
                timestamp=datetime.now(),
                duration=None,
                rating=rating,
                context={
                    'feedback_type': feedback_type,
                    'comment': comment
                }
            )
            self.recommendation_engine.add_user_interaction(user_interaction)
        
        self._refresh_feedback_table(); return self._save_persistent_data()

    def get_user_preferences(self) -> Dict[str, Any]:
        """获取用户偏好"""
        return self.user_preferences.copy()

    def set_recommendation_engine(self, engine: SmartRecommendationEngine):
        """设置推荐引擎"""
        self.recommendation_engine = engine

    def set_model_trainer(self, trainer: RecommendationModelTrainer):
        """设置模型训练器"""
        self.model_trainer = trainer

    def cleanup(self):
        """
        清理资源，防止内存泄漏
        
        此方法负责清理所有可能造成内存泄漏的资源，包括：
        1. 停止并删除定时器
        2. 断开并删除所有 Worker 对象的信号连接
        3. 删除所有 Worker 对象
        
        注意：此方法应该在窗口关闭时调用，以确保资源被正确释放
        """
        try:
            logger.info("开始清理资源...")

            # 步骤 1: 停止定时器
            # 定时器是 Qt 对象，需要显式停止和删除以防止内存泄漏
            if self.update_timer is not None:
                self.update_timer.stop()  # 停止定时器
                self.update_timer.deleteLater()  # 标记定时器对象为待删除
                self.update_timer = None  # 清除引用，帮助垃圾回收
                logger.debug("定时器已停止并清理")

            # 步骤 2: 清理 Worker 对象
            # Worker 对象通常包含信号连接，需要先断开连接再删除对象
            # 注意：必须先停止运行中的线程再删除，否则对运行中 QThread 直接
            # deleteLater() 会导致崩溃（R247 已确认的崩溃根因）
            workers = [
                'hybrid_worker',          # 混合推荐工作线程（QRunnable，线程池运行）
                'cache_warmup_worker',    # 缓存预热工作线程（QRunnable，线程池运行）
                'cache_clear_worker',      # 缓存清理工作线程（QRunnable，线程池运行）
                'cache_stats_worker',      # 缓存统计工作线程（QRunnable，线程池运行）
                '_recommendation_worker'    # 推荐加载工作线程（QThread）
            ]

            for worker_name in workers:
                worker = getattr(self, worker_name, None)
                if worker is not None:
                    # 步骤 2.1: 断开所有信号连接
                    # 信号连接如果不断开，会导致对象无法被正确释放
                    if hasattr(worker, 'signals'):
                        try:
                            worker.signals.disconnect()  # 断开所有信号连接
                        except Exception as e:
                            logger.warning(f"断开 {worker_name} 信号连接失败: {e}")

                    # 步骤 2.2: 停止 Worker（先停止再删除，防止崩溃）
                    try:
                        if isinstance(worker, QThread):
                            # QThread 子类：优先调用 stop()，否则请求中断
                            if hasattr(worker, 'stop') and callable(getattr(worker, 'stop')):
                                try:
                                    worker.stop()
                                except Exception:
                                    worker.requestInterruption()
                            else:
                                worker.requestInterruption()
                            if not worker.wait(3000):
                                logger.warning(f"{worker_name} 3秒内未停止，继续等待至多5秒")
                                worker.wait(5000)
                        elif hasattr(worker, 'cancel') and callable(getattr(worker, 'cancel')):
                            # QRunnable（线程池模式）：标记取消，由 QThreadPool 自动回收
                            worker.cancel()
                    except Exception as e:
                        logger.warning(f"停止 {worker_name} 失败: {e}")

                    # 步骤 2.3: 删除 Worker 对象
                    # deleteLater() 会安排对象在下一个事件循环中删除
                    # 注意：QRunnable 无 deleteLater 方法，由 QThreadPool 执行完成后自动删除
                    if hasattr(worker, 'deleteLater'):
                        worker.deleteLater()
                    setattr(self, worker_name, None)  # 清除引用
                    logger.debug(f"{worker_name} 已清理")

            # 步骤 3: 停止并清理连接测试线程（ConnectionTestWorker）
            if getattr(self, '_connection_test_worker', None) is not None:
                try:
                    if self._connection_test_worker.isRunning():
                        self._connection_test_worker.requestInterruption()
                        if not self._connection_test_worker.wait(3000):
                            logger.warning("连接测试线程3秒内未停止，继续等待至多5秒")
                            self._connection_test_worker.wait(5000)
                    (self._connection_test_worker.deleteLater() if hasattr(self._connection_test_worker, 'deleteLater') else None)
                except Exception as e:
                    logger.warning(f"停止连接测试线程失败: {e}")
                self._connection_test_worker = None
                logger.debug("连接测试线程已清理")

            logger.info("资源清理完成")
        except Exception as e:
            logger.error(f"资源清理失败: {e}")

    def closeEvent(self, event):
        """窗口关闭事件"""
        logger.info("窗口关闭，清理资源...")
        self.cleanup()
        super().closeEvent(event)

    def __del__(self):
        """析构函数"""
        try:
            self.cleanup()
        except Exception as e:
            pass
