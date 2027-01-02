from loguru import logger
"""
热点分析标签页模块
"""

from typing import Dict, Any, List, Optional
from PyQt5.QtWidgets import *
from PyQt5.QtCore import *
from PyQt5.QtGui import *
import numpy as np
import pandas as pd
from datetime import datetime, timedelta
import time
import os

from .base_tab import BaseAnalysisTab
from utils.config_manager import ConfigManager
from core.utils.user_error import show_user_error


def _safe_num(value, default: float = 0.0) -> float:
    """安全转换为浮点数 (容错 None/字符串/缺失值)"""
    try:
        import math as _m
        if value is None or isinstance(value, bool):
            return default
        if isinstance(value, str):
            value = value.strip().replace('%', '').replace(',', '')
            if value in ('', '-', '--', 'nan', 'None'):
                return default
            _v = float(value)
            return _v if _m.isfinite(_v) else default
        if isinstance(value, (int, float)):
            num = float(value)
            if pd.isna(num) or not _m.isfinite(num):
                return default
            return num
        return default
    except (TypeError, ValueError):
        return default


def _classify_heat(heat: float) -> str:
    """按热度指数分级 (与 update_hotspot_display 颜色逻辑对齐)"""
    if heat >= 30:
        return "超级热点"
    if heat >= 15:
        return "强势热点"
    if heat >= 5:
        return "一般热点"
    return "关注"


def _record_hotspot_filter_stats(tab, key, candidates, kept, filtered, **extra):
    """阈值过滤计数披露;模块函数兼容未绑定调用(SimpleNamespace替身)。"""
    try:
        _stats = getattr(tab, 'hotspot_filter_stats', None)
    except Exception:
        _stats = None
    if not isinstance(_stats, dict):
        _stats = {}
        try:
            tab.hotspot_filter_stats = _stats
        except Exception:
            pass
    _stats[key] = {'candidates': int(candidates), 'kept': int(kept),
                   'filtered': int(filtered), **extra}


class FundFlowWorker(QThread):
    """资金流数据异步查询Worker"""
    # 定义信号
    finished = pyqtSignal(dict)  # 查询完成信号，携带数据
    error = pyqtSignal(str)  # 错误信号
    
    def __init__(self, data_manager, parent=None):
        super().__init__(parent)
        self.data_manager = data_manager
    
    def run(self):
        """后台执行资金流查询"""
        try:
            logger.info("开始异步查询板块资金流数据...")
            fund_flow_data = self.data_manager.get_fund_flow()
            logger.info(f"资金流数据查询完成")
            self.finished.emit(fund_flow_data if fund_flow_data else {})
        except Exception as e:
            logger.error(f"资金流数据查询失败: {e}")
            self.error.emit(str(e))


class HotspotAnalysisTab(BaseAnalysisTab):
    """热点分析标签页"""

    # 定义信号
    hotspot_analysis_completed = pyqtSignal(dict)
    
    # 跳过K线数据设置（热点分析不需要个股K线数据，资金流查询已改为异步避免阻塞）
    skip_kdata = True

    def __init__(self, config_manager: Optional[ConfigManager] = None, service_container=None):
        self.service_container = service_container
        super().__init__(config_manager)
        self.hotspot_results = []
        self.hotspot_statistics = {}
        self.sector_rankings = []
        self.leading_stocks = []
        self.theme_opportunities = []
        self.hotspot_filter_stats = {}  # 阈值过滤计数披露(候选/入选/过滤)
        self.sector_rotation = None  # 未接入,不冒充已分析
        self.hotspot_persistence = None
        
        # 异步Worker相关
        self.fund_flow_worker = None
        self.data_manager = None

    def create_ui(self):
        """创建热点分析UI"""
        layout = QVBoxLayout(self)

        # 热点类型选择区域
        self.types_group = self.create_types_section()
        layout.addWidget(self.types_group)

        # 参数配置区域
        self.params_group = self.create_params_section()
        layout.addWidget(self.params_group)

        # 分析控制区域
        self.control_group = self.create_control_section()
        layout.addWidget(self.control_group)

        # 结果显示区域
        self.results_group = self.create_results_section()
        layout.addWidget(self.results_group)

    def _setup_responsive_constraints(self):
        """设置响应式布局约束"""
        self._register_responsive_component('control_group', self.control_group)
        self._register_responsive_component('scroll_area', self.results_group)

    def create_types_section(self):
        """创建热点类型选择区域"""
        types_group = QGroupBox("热点分析类型")
        layout = QGridLayout(types_group)

        # 板块热点
        self.sector_cb = QCheckBox("板块热点分析")
        self.sector_cb.setChecked(True)
        self.sector_cb.setToolTip("分析各行业板块的热度排名")
        layout.addWidget(self.sector_cb, 0, 0)

        # 主题热点
        self.theme_cb = QCheckBox("主题热点分析")
        self.theme_cb.setChecked(True)
        self.theme_cb.setToolTip("分析当前热门投资主题")
        layout.addWidget(self.theme_cb, 0, 1)

        # 龙头股分析
        self.leading_cb = QCheckBox("龙头股分析")
        self.leading_cb.setChecked(True)
        self.leading_cb.setToolTip("识别各板块的龙头股票")
        layout.addWidget(self.leading_cb, 0, 2)

        # 资金流向
        self.flow_cb = QCheckBox("资金流向分析")
        self.flow_cb.setChecked(True)
        self.flow_cb.setToolTip("分析资金流向热点板块")
        layout.addWidget(self.flow_cb, 1, 0)

        # 板块轮动
        self.rotation_cb = QCheckBox("板块轮动分析（未接入）")
        self.rotation_cb.setChecked(False)
        self.rotation_cb.setEnabled(False)
        self.rotation_cb.setToolTip("未接入:无历史板块序列数据源,暂不可选")
        layout.addWidget(self.rotation_cb, 1, 1)

        # 热点持续性
        self.persistence_cb = QCheckBox("热点持续性分析（未接入）")
        self.persistence_cb.setChecked(False)
        self.persistence_cb.setEnabled(False)
        self.persistence_cb.setToolTip("未接入:无历史热点序列数据源,暂不可选")
        layout.addWidget(self.persistence_cb, 1, 2)

        return types_group

    def create_params_section(self):
        """创建参数配置区域"""
        params_group = QGroupBox("热点分析参数")
        layout = QGridLayout(params_group)

        # 显示条数(数据源为当日快照,非天数时间窗;参数名 period 保留兼容)
        layout.addWidget(QLabel("显示条数:"), 0, 0)
        self.period_spin = QSpinBox()
        self.period_spin.setRange(1, 60)
        self.period_spin.setValue(5)
        self.period_spin.setSuffix("条")
        self.period_spin.setToolTip("每类结果最多显示条数;数据源为当日快照,不是天数窗口")
        layout.addWidget(self.period_spin, 0, 1)

        # 热度阈值
        layout.addWidget(QLabel("热度阈值:"), 0, 2)
        self.heat_threshold_spin = QDoubleSpinBox()
        self.heat_threshold_spin.setRange(0.1, 5.0)
        self.heat_threshold_spin.setValue(1.5)
        self.heat_threshold_spin.setDecimals(1)
        self.heat_threshold_spin.setToolTip("板块热度指数/龙头量比/主题热度评分的最低门槛")
        layout.addWidget(self.heat_threshold_spin, 0, 3)

        # 涨幅阈值
        layout.addWidget(QLabel("涨幅阈值:"), 1, 0)
        self.gain_threshold_spin = QDoubleSpinBox()
        self.gain_threshold_spin.setRange(1.0, 50.0)
        self.gain_threshold_spin.setValue(5.0)
        self.gain_threshold_spin.setSuffix("%")
        layout.addWidget(self.gain_threshold_spin, 1, 1)

        # 成交量倍数
        self.volume_multiplier_spin = QDoubleSpinBox()
        layout.addWidget(QLabel("成交量倍数:"), 1, 2)
        self.volume_multiplier_spin.setRange(1.0, 10.0)
        self.volume_multiplier_spin.setValue(2.0)
        self.volume_multiplier_spin.setDecimals(1)
        self.volume_multiplier_spin.setToolTip("板块成交额相对全市场板块成交额中位数的最低倍数")
        layout.addWidget(self.volume_multiplier_spin, 1, 3)

        return params_group

    def create_control_section(self):
        """创建分析控制区域"""
        control_group = QGroupBox("热点分析控制")
        layout = QHBoxLayout(control_group)

        # 开始分析按钮
        analyze_btn = QPushButton("开始热点分析")
        analyze_btn.setStyleSheet(
            "QPushButton { background-color: #28a745; color: white; font-weight: bold; }")
        analyze_btn.clicked.connect(self.analyze_hotspot)
        layout.addWidget(analyze_btn)

        # 实时监控按钮
        monitor_btn = QPushButton("实时监控")
        monitor_btn.setStyleSheet(
            "QPushButton { background-color: #17a2b8; color: white; font-weight: bold; }")
        monitor_btn.clicked.connect(self.start_monitor)
        layout.addWidget(monitor_btn)

        # 清除结果按钮
        clear_btn = QPushButton("清除结果")
        clear_btn.setStyleSheet(
            "QPushButton { background-color: #dc3545; color: white; }")
        clear_btn.clicked.connect(self.clear_hotspot)
        layout.addWidget(clear_btn)

        # 导出结果按钮
        export_btn = QPushButton("导出热点分析")
        export_btn.setStyleSheet(
            "QPushButton { background-color: #fd7e14; color: white; }")
        export_btn.clicked.connect(self.export_hotspot_analysis)
        layout.addWidget(export_btn)

        layout.addStretch()
        return control_group

    def create_results_section(self):
        """创建结果显示区域"""
        results_group = QGroupBox("热点分析结果")
        layout = QVBoxLayout(results_group)

        # 热点概览
        overview_group = QGroupBox("热点概览")
        overview_layout = QHBoxLayout(overview_group)

        # 热点板块数
        hotspot_card = QFrame()
        hotspot_card.setFrameStyle(QFrame.StyledPanel)
        hotspot_layout = QVBoxLayout(hotspot_card)
        hotspot_layout.addWidget(QLabel("热点板块"))

        self.hotspot_count_label = QLabel("0")
        self.hotspot_count_label.setAlignment(Qt.AlignCenter)
        self.hotspot_count_label.setStyleSheet(
            "QLabel { font-size: 24px; font-weight: bold; color: #dc3545; }")
        hotspot_layout.addWidget(self.hotspot_count_label)

        overview_layout.addWidget(hotspot_card)

        # 龙头股数
        leading_card = QFrame()
        leading_card.setFrameStyle(QFrame.StyledPanel)
        leading_layout = QVBoxLayout(leading_card)
        leading_layout.addWidget(QLabel("龙头股"))

        self.leading_count_label = QLabel("0")
        self.leading_count_label.setAlignment(Qt.AlignCenter)
        self.leading_count_label.setStyleSheet(
            "QLabel { font-size: 24px; font-weight: bold; color: #28a745; }")
        leading_layout.addWidget(self.leading_count_label)

        overview_layout.addWidget(leading_card)

        # 主题机会
        theme_card = QFrame()
        theme_card.setFrameStyle(QFrame.StyledPanel)
        theme_layout = QVBoxLayout(theme_card)
        theme_layout.addWidget(QLabel("主题机会"))

        self.theme_count_label = QLabel("0")
        self.theme_count_label.setAlignment(Qt.AlignCenter)
        self.theme_count_label.setStyleSheet(
            "QLabel { font-size: 24px; font-weight: bold; color: #007bff; }")
        theme_layout.addWidget(self.theme_count_label)

        overview_layout.addWidget(theme_card)

        # 市场热度
        heat_card = QFrame()
        heat_card.setFrameStyle(QFrame.StyledPanel)
        heat_layout = QVBoxLayout(heat_card)
        heat_layout.addWidget(QLabel("市场热度"))

        self.market_heat_label = QLabel("中等")
        self.market_heat_label.setAlignment(Qt.AlignCenter)
        self.market_heat_label.setStyleSheet(
            "QLabel { font-size: 18px; font-weight: bold; color: #ffc107; }")
        heat_layout.addWidget(self.market_heat_label)

        overview_layout.addWidget(heat_card)

        layout.addWidget(overview_group)

        # 详细分析结果标签页
        self.results_tab_widget = QTabWidget()

        # 板块热点标签页
        self.sector_tab = self.create_sector_results_tab()
        self.results_tab_widget.addTab(self.sector_tab, "板块热点")

        # 龙头股标签页
        self.leading_tab = self.create_leading_results_tab()
        self.results_tab_widget.addTab(self.leading_tab, "龙头股")

        # 主题机会标签页
        self.theme_tab = self.create_theme_results_tab()
        self.results_tab_widget.addTab(self.theme_tab, "主题机会")

        # 资金流向标签页
        self.flow_tab = self.create_flow_results_tab()
        self.results_tab_widget.addTab(self.flow_tab, "资金流向")

        layout.addWidget(self.results_tab_widget)
        return results_group

    def create_sector_results_tab(self):
        """创建板块热点结果标签页"""
        tab = QWidget()
        layout = QVBoxLayout(tab)

        self.sector_table = QTableWidget()
        self.sector_table.setColumnCount(7)
        self.sector_table.setHorizontalHeaderLabels([
            "板块名称", "热度指数", "涨跌幅", "成交量比", "领涨股", "上涨家数", "热点等级"
        ])
        self.sector_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.sector_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.sector_table.setAlternatingRowColors(True)
        self.sector_table.setSortingEnabled(True)
        
        header = self.sector_table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.Stretch)
        header.setStretchLastSection(False)

        layout.addWidget(self.sector_table)
        return tab

    def create_leading_results_tab(self):
        """创建龙头股结果标签页"""
        tab = QWidget()
        layout = QVBoxLayout(tab)

        self.leading_table = QTableWidget()
        self.leading_table.setColumnCount(8)
        self.leading_table.setHorizontalHeaderLabels([
            "股票代码", "股票名称", "所属板块", "涨跌幅", "成交量比", "龙头指数", "市值", "地位"
        ])
        self.leading_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.leading_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.leading_table.setAlternatingRowColors(True)
        self.leading_table.setSortingEnabled(True)
        
        header = self.leading_table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.Stretch)
        header.setStretchLastSection(False)

        layout.addWidget(self.leading_table)
        return tab

    def create_theme_results_tab(self):
        """创建主题机会结果标签页"""
        tab = QWidget()
        layout = QVBoxLayout(tab)

        self.theme_table = QTableWidget()
        self.theme_table.setColumnCount(6)
        self.theme_table.setHorizontalHeaderLabels([
            "主题名称", "热度评分", "相关股票数", "平均涨幅", "资金关注度", "投资机会"
        ])
        self.theme_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.theme_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.theme_table.setAlternatingRowColors(True)
        self.theme_table.setSortingEnabled(True)
        
        header = self.theme_table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.Stretch)
        header.setStretchLastSection(False)

        layout.addWidget(self.theme_table)
        return tab

    def create_flow_results_tab(self):
        """创建资金流向结果标签页"""
        tab = QWidget()
        layout = QVBoxLayout(tab)

        self.flow_table = QTableWidget()
        self.flow_table.setColumnCount(6)
        self.flow_table.setHorizontalHeaderLabels([
            "板块名称", "主力净流入", "散户净流入", "总净流入", "流入强度", "资金偏好"
        ])
        self.flow_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.flow_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.flow_table.setAlternatingRowColors(True)
        self.flow_table.setSortingEnabled(True)
        
        header = self.flow_table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.Stretch)
        header.setStretchLastSection(False)

        layout.addWidget(self.flow_table)
        return tab

    def analyze_hotspot(self):
        """执行热点分析"""
        try:
            self.show_loading("正在进行热点分析...")

            # 获取参数
            period = self.period_spin.value()
            heat_threshold = self.heat_threshold_spin.value()
            gain_threshold = self.gain_threshold_spin.value()  # 百分点,与涨跌幅同单位
            volume_multiplier = self.volume_multiplier_spin.value()

            # 执行分析
            self.hotspot_results = []
            current_time = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

            if self.sector_cb.isChecked():
                self.analyze_sector_hotspots(
                    period, heat_threshold, gain_threshold, volume_multiplier)

            if self.leading_cb.isChecked():
                self.analyze_leading_stocks(
                    period, heat_threshold, gain_threshold)

            if self.theme_cb.isChecked():
                self.analyze_theme_opportunities(period, heat_threshold)

            if self.flow_cb.isChecked():
                self.analyze_capital_flow(period)

            # 轮动/持续性未接入:勾选框已禁用,即使被程序置选也不报完成
            if self.rotation_cb.isChecked():
                self.analyze_sector_rotation(period)
            if self.persistence_cb.isChecked():
                self.analyze_hotspot_persistence(period)

            # 更新显示
            self.update_hotspot_display()
            self.update_hotspot_statistics()

            # R254-P2: 热点结果落库 (板块热度/主题机会), 失败仅告警不阻断 UI
            self._persist_hotspot_results()

            # 发送完成信号
            self.hotspot_analysis_completed.emit({
                'results': self.hotspot_results,
                'statistics': self.hotspot_statistics,
                'sector_rankings': self.sector_rankings,
                'leading_stocks': self.leading_stocks,
                'theme_opportunities': self.theme_opportunities,
                'filter_stats': getattr(self, 'hotspot_filter_stats', {}),
                'sector_rotation': None,
                'hotspot_persistence': None,
                'not_implemented': ['sector_rotation', 'hotspot_persistence'],
            })

        except Exception as e:
            logger.error(f"热点分析失败: {str(e)}")
            show_user_error(self, "错误", e, context='热点分析失败:', level='critical')
        finally:
            self.hide_loading()

    def _persist_hotspot_results(self):
        """将热点分析结果落库 (板块热度 → SECTOR_DATA, 主题机会 → CONCEPT_DATA)

        R254-P2: 落库前把中文列映射为英文列, 防止通用建表分支产生中文列名;
        资产类型统一使用 SECTOR (会被 _map_asset_type_to_database 归一到 SECTOR 库);
        整体 try/except 包裹, 失败仅告警不阻断 UI。
        """
        try:
            from core.asset_database_manager import get_asset_separated_database_manager
            from core.plugin_types import AssetType, DataType
            asset_manager = get_asset_separated_database_manager()

            # 板块热度 → SECTOR_DATA
            sector_df = self._build_hotspot_persist_frame(
                self.sector_rankings,
                {'板块名称': 'sector_name', '板块代码': 'sector_code',
                 '热度指数': 'heat_score', '涨跌幅': 'change_pct',
                 '成交量比': 'turnover_rate'})
            if sector_df is not None:
                asset_manager.store_standardized_data(
                    sector_df, AssetType.SECTOR, DataType.SECTOR_DATA)

            # 主题机会 → CONCEPT_DATA
            theme_df = self._build_hotspot_persist_frame(
                self.theme_opportunities,
                {'主题名称': 'concept_name', '热度评分': 'heat_score',
                 '平均涨幅': 'change_pct', '相关股票数': 'stock_count'})
            if theme_df is not None:
                asset_manager.store_standardized_data(
                    theme_df, AssetType.SECTOR, DataType.CONCEPT_DATA)

        except Exception as e:
            logger.warning(f"热点结果落库失败(不阻断UI): {e}")

    @staticmethod
    def _build_hotspot_persist_frame(records, col_map):
        """将中文键记录列表标准化为英文列 DataFrame (供 store_standardized_data 落库)

        数值字符串列 (热度指数/热度评分/涨跌幅/成交量比/平均涨幅/相关股票数) 统一转 float,
        避免中文列名与字符串数值落入通用建表分支; 空记录返回 None。
        """
        if not records:
            return None
        numeric_cols = {'heat_score', 'change_pct', 'turnover_rate', 'stock_count'}
        rows = []
        for rec in records:
            row = {}
            for cn_key, en_key in col_map.items():
                value = rec.get(cn_key, '')
                if en_key in numeric_cols:
                    row[en_key] = _safe_num(value)
                else:
                    row[en_key] = value
            rows.append(row)
        return pd.DataFrame(rows)

    def _record_filter_stats(self, key, candidates, kept, filtered, **extra):
        _record_hotspot_filter_stats(self, key, candidates, kept, filtered, **extra)

    def analyze_sector_hotspots(self, period: int, heat_threshold: float, gain_threshold: float, volume_multiplier: float):
        """分析板块热点(AkShare当日快照)。period=显示条数;入选须同时满足:
        热度指数>=heat_threshold、涨跌幅(百分点)>=gain_threshold、
        成交额/全板块成交额中位数>=volume_multiplier。过滤计数见 hotspot_filter_stats。"""
        try:
            self.sector_rankings = []
            try:
                import akshare as ak
            except ImportError:
                logger.warning("akshare 未安装，板块热点分析返回空结果。")
                return

            df = ak.stock_board_industry_name_em()
            if df is None or df.empty:
                logger.warning("akshare 未返回行业板块行情数据")
                return

            # 成交额列兼容：部分版本无'成交额'列时使用'总市值'兜底
            if '成交额' in df.columns:
                amount_col = '成交额'
            elif '总市值' in df.columns:
                amount_col = '总市值'
            else:
                amount_col = None
            max_amount = max(df[amount_col].apply(_safe_num).max(), 1.0) if amount_col else 1.0
            _amounts = sorted(_safe_num(v) for v in df[amount_col]) if amount_col else []
            _pos = [a for a in _amounts if a > 0]
            median_amount = _pos[len(_pos) // 2] if _pos else 0.0

            rankings = []
            _candidates = 0
            _filtered = 0
            for _, row in df.iterrows():
                name = str(row.get('板块名称', row.get('名称', '')))
                if not name or name == 'nan':
                    continue
                change_pct = _safe_num(row.get('涨跌幅'))
                turnover = _safe_num(row.get('换手率'))
                amount = _safe_num(row.get(amount_col)) if amount_col else 0.0

                # 热度 = 涨跌幅*0.5 + 换手率*0.3 + 成交额(归一化)*0.2
                heat = change_pct * 0.5 + turnover * 0.3 + (amount / max_amount) * 100.0 * 0.2
                _candidates += 1
                _vol_mult = (amount / median_amount) if median_amount > 0 else None
                if (heat < heat_threshold or change_pct < gain_threshold
                        or (_vol_mult is None and volume_multiplier > 0)
                        or (_vol_mult is not None and _vol_mult < volume_multiplier)):
                    _filtered += 1
                    continue
                rankings.append({
                    '板块名称': name,
                    '板块代码': str(row.get('板块代码', '')),
                    '热度指数': f"{heat:.1f}",
                    '涨跌幅': f"{change_pct:+.2f}%",
                    '成交量比': f"{turnover:.2f}%",
                    '领涨股': str(row.get('领涨股票', '')),
                    '上涨家数': str(int(_safe_num(row.get('上涨家数')))),
                    '热点等级': _classify_heat(heat),
                })

            rankings.sort(key=lambda x: float(x['热度指数']), reverse=True)
            self.sector_rankings = rankings[:max(1, int(period))]
            _record_hotspot_filter_stats(self, 'sector', _candidates, len(rankings), _filtered,
                                      shown=len(self.sector_rankings))
            logger.info(f"板块热点分析完成，候选 {_candidates}、阈值过滤 {_filtered}、"
                        f"入选 {len(rankings)}、显示 {len(self.sector_rankings)} 个板块")
        except Exception as e:
            logger.error(f"板块热点分析失败: {str(e)}")
            self.sector_rankings = []

    def analyze_leading_stocks(self, period: int, heat_threshold: float, gain_threshold: float):
        """分析龙头股(AkShare)。period=显示条数;候选须涨跌幅(百分点)>=gain_threshold
        且量比>=heat_threshold,先过滤再取每板块涨幅最大者。过滤计数见 hotspot_filter_stats。"""
        try:
            self.leading_stocks = []
            try:
                import akshare as ak
            except ImportError:
                logger.warning("akshare 未安装，龙头股分析返回空结果。")
                return

            # 优先使用板块热点分析结果, 其次直接查询行业板块行情
            top_sectors = getattr(self, 'sector_rankings', None) or []
            if not top_sectors:
                try:
                    board_df = ak.stock_board_industry_name_em()
                    if board_df is None or board_df.empty:
                        logger.warning("akshare 未返回行业板块行情数据，龙头股分析返回空结果。")
                        return
                    top_sectors = [
                        {'板块名称': str(r.get('板块名称', '')),
                         '板块代码': str(r.get('板块代码', ''))}
                        for _, r in board_df.head(3).iterrows()]
                except Exception as e:
                    logger.error(f"获取行业板块行情失败: {e}")
                    return

            results = []
            _candidates = 0
            _filtered = 0
            for sector in top_sectors[:3]:
                sector_name = str(sector.get('板块名称', ''))
                sector_code = str(sector.get('板块代码', ''))
                if not sector_code or sector_code == 'nan':
                    continue
                try:
                    cons_df = ak.stock_board_industry_cons_em(symbol=sector_code)
                    if cons_df is None or cons_df.empty:
                        continue
                except Exception as e:
                    logger.warning(f"获取板块 {sector_name} 成分股失败: {e}")
                    continue

                # 取涨幅最大股 (成交额作次排序)
                valid = []
                for _, row in cons_df.iterrows():
                    code = str(row.get('代码', ''))
                    if not code or code == 'nan':
                        continue
                    _candidates += 1
                    _chg = _safe_num(row.get('涨跌幅'))
                    _vr = row.get('量比')
                    _vr = _safe_num(_vr, default=float('nan'))
                    if _chg < gain_threshold or _vr != _vr or _vr < heat_threshold:
                        _filtered += 1
                        continue
                    valid.append((_chg, _safe_num(row.get('成交额')), row))
                if not valid:
                    continue
                valid.sort(key=lambda x: (x[0], x[1]), reverse=True)
                change, amount, row = valid[0]

                leader_index = change * 0.7 + (amount / 1e8) * 0.3
                results.append({
                    '股票代码': str(row.get('代码', '')),
                    '股票名称': str(row.get('名称', '')),
                    '所属板块': sector_name,
                    '涨跌幅': f"{change:+.2f}%",
                    '成交量比': f"{_safe_num(row.get('量比')):.2f}",
                    '龙头指数': f"{leader_index:.1f}",
                    '市值': f"{_safe_num(row.get('总市值')) / 1e8:.0f}亿",
                    '地位': '领涨龙头' if change > 0 else '防御龙头',
                })

            self.leading_stocks = results[:max(1, int(period))]
            _record_hotspot_filter_stats(self, 'leading', _candidates, len(results), _filtered,
                                      shown=len(self.leading_stocks))
            logger.info(f"龙头股分析完成，候选 {_candidates}、阈值过滤 {_filtered}、"
                        f"入选 {len(results)}、显示 {len(self.leading_stocks)} 只龙头股")
        except Exception as e:
            logger.error(f"龙头股分析失败: {str(e)}")
            self.leading_stocks = []

    def analyze_theme_opportunities(self, period: int, heat_threshold: float):
        """分析主题机会(AkShare当日快照)。period=显示条数;
        热度评分=max(涨跌幅,0)*10 须>=heat_threshold。过滤计数见 hotspot_filter_stats。"""
        try:
            self.theme_opportunities = []
            try:
                import akshare as ak
            except ImportError:
                logger.warning("akshare 未安装，主题机会分析返回空结果。")
                return

            df = ak.stock_board_concept_name_em()
            if df is None or df.empty:
                logger.warning("akshare 未返回概念板块行情数据")
                return

            def _rank_opportunity(change: float) -> str:
                if change >= 4:
                    return "强烈推荐"
                if change >= 2:
                    return "值得关注"
                if change < 0:
                    return "谨慎观望"
                return "一般"

            sorted_df = df.sort_values(by='涨跌幅', ascending=False) if '涨跌幅' in df.columns else df
            opportunities = []
            _candidates = 0
            _filtered = 0
            for _, row in sorted_df.iterrows():
                name = str(row.get('概念名称', row.get('板块名称', '')))
                if not name or name == 'nan':
                    continue
                change = _safe_num(row.get('涨跌幅'))
                _candidates += 1
                if max(change * 10, 0) < heat_threshold:
                    _filtered += 1
                    continue
                up_count = _safe_num(row.get('上涨家数'))
                down_count = _safe_num(row.get('下跌家数'))
                total_count = int(up_count + down_count) if (up_count or down_count) else 0
                turnover = _safe_num(row.get('换手率'))
                opportunities.append({
                    '主题名称': name,
                    '热度评分': f"{max(change * 10, 0):.0f}",
                    '相关股票数': str(total_count),
                    '平均涨幅': f"{change:+.2f}%",
                    '资金关注度': '高' if turnover >= 5 else ('中' if turnover >= 2 else '低'),
                    '投资机会': _rank_opportunity(change),
                })

            self.theme_opportunities = opportunities[:max(1, int(period))]
            _record_hotspot_filter_stats(self, 'theme', _candidates, len(opportunities), _filtered,
                                      shown=len(self.theme_opportunities))
            logger.info(f"主题机会分析完成，候选 {_candidates}、阈值过滤 {_filtered}、"
                        f"入选 {len(opportunities)}、显示 {len(self.theme_opportunities)} 个主题")
        except Exception as e:
            logger.error(f"主题机会分析失败: {str(e)}")
            self.theme_opportunities = []

    def analyze_capital_flow(self, period: int):
        """分析资金流向（异步） - 使用真实数据"""
        try:
            self.capital_flow = []

            # 确保有数据管理器 - 使用工厂方法获取正确实例
            if not self.data_manager:
                try:
                    from utils.manager_factory import get_manager_factory, get_data_manager
                    factory = get_manager_factory()
                    self.data_manager = get_data_manager()
                except ImportError:
                    # 降级方案：使用统一数据管理器
                    from core.services.unified_data_manager import get_unified_data_manager
                    self.data_manager = get_unified_data_manager()

            # 停止之前的Worker（如果存在）
            if self.fund_flow_worker and self.fund_flow_worker.isRunning():
                logger.info("停止之前的资金流查询...")
                self.fund_flow_worker.quit()
                self.fund_flow_worker.wait()

            # 创建并启动异步Worker
            logger.info("启动异步资金流查询...")
            self.fund_flow_worker = FundFlowWorker(self.data_manager, self)
            self.fund_flow_worker.finished.connect(self._on_fund_flow_finished)
            self.fund_flow_worker.error.connect(self._on_fund_flow_error)
            self.fund_flow_worker.start()
            
            # 显示加载状态
            self.show_loading("正在异步查询板块资金流数据，请稍候...")

        except Exception as e:
            logger.error(f"启动资金流向分析失败: {str(e)}")
            self.hide_loading()
    
    def _on_fund_flow_finished(self, fund_flow_data: dict):
        """资金流数据查询完成回调"""
        try:
            logger.info("处理资金流查询结果...")
            self.hide_loading()
            
            if fund_flow_data and 'sector_flow_rank' in fund_flow_data:
                sector_df = fund_flow_data['sector_flow_rank']

                if not sector_df.empty:
                    # 处理前10个板块
                    top_sectors = sector_df.head(10)

                    for _, row in top_sectors.iterrows():
                        sector_name = row.get('板块', row.get('industry', '未知板块'))

                        # 获取各种资金流数据
                        main_inflow = self._parse_flow_value(row.get('今日主力净流入-净额', row.get('主力净流入-净额', 0)))
                        retail_inflow = self._parse_flow_value(row.get('今日散户净流入-净额', row.get('散户净流入-净额', 0)))
                        if main_inflow is None or retail_inflow is None:
                            continue
                        total_inflow = main_inflow + retail_inflow

                        # 计算流入强度
                        abs_total = abs(total_inflow)
                        if abs_total > 150000000:  # 1.5亿
                            intensity = "极强"
                        elif abs_total > 80000000:  # 8000万
                            intensity = "强"
                        elif abs_total > 30000000:  # 3000万
                            intensity = "中等"
                        else:
                            intensity = "弱"

                        # 判断资金偏好
                        if abs(main_inflow) > abs(retail_inflow) * 2:
                            preference = "机构偏好"
                        elif abs(retail_inflow) > abs(main_inflow) * 2:
                            preference = "散户偏好"
                        else:
                            preference = "均衡流入"

                        self.capital_flow.append({
                            '板块名称': sector_name,
                            '主力净流入': f"{main_inflow/10000:.0f}万",
                            '散户净流入': f"{retail_inflow/10000:.0f}万",
                            '总净流入': f"{total_inflow/10000:.0f}万",
                            '流入强度': intensity,
                            '资金偏好': preference
                        })

                    logger.info(f"资金流向分析完成，共分析 {len(self.capital_flow)} 个板块")
                else:
                    logger.warning("板块资金流数据为空")
            else:
                logger.warning("未获取到板块资金流数据")

            # 降级估算路径 (R254-P2): 真实资金流数据为空时, 基于板块涨跌幅估算资金流
            if not self.capital_flow and hasattr(self, 'sector_rankings') and self.sector_rankings:
                self._analyze_capital_flow_from_rankings()

            # 刷新资金流向表格 (修复 H4: 异步数据填充后必须重新渲染, 否则 flow_table 恒为空)
            self.update_hotspot_display()

        except Exception as e:
            logger.error(f"处理资金流数据失败: {str(e)}")
            self.hide_loading()
    
    def _on_fund_flow_error(self, error_msg: str):
        """资金流数据查询失败回调"""
        try:
            logger.error(f"资金流数据查询失败: {error_msg}")
            self.hide_loading()
            
            # 降级估算路径 (R254-P2): 查询失败时使用板块排行数据估算资金流
            if hasattr(self, 'sector_rankings') and self.sector_rankings:
                logger.info("使用板块排行数据作为降级估算方案...")
                self._analyze_capital_flow_from_rankings()
            else:
                QMessageBox.warning(self, "提示", f"资金流数据获取失败：{error_msg}\n建议稍后重试")
                
        except Exception as e:
            logger.error(f"处理资金流错误失败: {str(e)}")

    def _parse_flow_value(self, value):
        """解析资金流数值"""
        try:
            if isinstance(value, str):
                # 处理带单位的字符串
                if '万' in value:
                    return float(value.replace('万', '')) * 10000
                elif '亿' in value:
                    return float(value.replace('亿', '')) * 100000000
                else:
                    return float(value)
            elif isinstance(value, (int, float)):
                return float(value)
            else:
                return None
        except Exception:
            return None

    def _analyze_capital_flow_from_rankings(self):
        """从板块排行数据分析资金流向（降级估算路径, R254-P2 显式标注'估算'）"""
        try:
            for sector_data in self.sector_rankings[:10]:
                sector_name = sector_data.get('板块名称', '未知板块')

                # 基于涨跌幅估算资金流 (降级估算路径: 无真实资金流数据,
                # 估算结果仅供展示参考, 通过 '数据来源': '估算' 显式标注)
                change_pct = sector_data.get('涨跌幅', 0)
                if isinstance(change_pct, str):
                    change_pct = float(change_pct.replace('%', ''))

                # 估算逻辑 (非真实数据): 按涨跌幅估算资金流
                # R6: fixed 70/30 split made 资金偏好 a pure function of
                # sign(change); no split/preference/intensity inference.
                self.capital_flow.append({
                    '板块名称': sector_name,
                    '主力净流入': '暂无数据',
                    '散户净流入': '暂无数据',
                    '总净流入': '暂无数据',
                    '流入强度': '暂无数据',
                    '资金偏好': '暂无数据',
                    '数据来源': '估算'
                })

            logger.info(f"使用排行数据估算资金流向完成，共 {len(self.capital_flow)} 个板块")

        except Exception as e:
            logger.error(f"从排行数据分析资金流向失败: {str(e)}")

    def analyze_sector_rotation(self, period: int):
        """板块轮动未接入(无历史板块序列):明示未实现,不报完成。"""
        self.sector_rotation = None
        logger.warning("板块轮动分析未接入:无历史板块序列数据源,未执行")
        return None

    def analyze_hotspot_persistence(self, period: int):
        """热点持续性未接入(无历史热点序列):明示未实现,不报完成。"""
        self.hotspot_persistence = None
        logger.warning("热点持续性分析未接入:无历史热点序列数据源,未执行")
        return None

    def start_monitor(self):
        """开始实时监控"""
        try:
            QMessageBox.information(
                self, "监控启动",
                "实时热点监控为手动刷新模式：请使用「开始热点分析」按钮手动刷新数据。\n"
                "自动定时刷新（QTimer）将在接入真实数据源后启用。")
            # 注(H6): 移除"每5分钟更新一次"的虚假宣称; 自动定时刷新待真实数据源接入后实现

        except Exception as e:
            logger.error(f"启动监控失败: {str(e)}")
            show_user_error(self, "错误", e, context='启动监控失败:', level='critical')

    def update_hotspot_display(self):
        """更新热点分析显示"""
        try:
            # 更新板块热点表格
            if hasattr(self, 'sector_rankings'):
                self.sector_table.setRowCount(len(self.sector_rankings))
                for i, sector in enumerate(self.sector_rankings):
                    self.sector_table.setItem(
                        i, 0, QTableWidgetItem(sector['板块名称']))
                    self.sector_table.setItem(
                        i, 1, QTableWidgetItem(sector['热度指数']))

                    # 涨跌幅带颜色显示
                    gain_item = QTableWidgetItem(sector['涨跌幅'])
                    if '+' in sector['涨跌幅']:
                        gain_item.setForeground(QColor("red"))
                    else:
                        gain_item.setForeground(QColor("green"))
                    self.sector_table.setItem(i, 2, gain_item)

                    self.sector_table.setItem(
                        i, 3, QTableWidgetItem(sector['成交量比']))
                    self.sector_table.setItem(
                        i, 4, QTableWidgetItem(sector['领涨股']))
                    self.sector_table.setItem(
                        i, 5, QTableWidgetItem(sector['上涨家数']))

                    # 热点等级带颜色显示
                    level_item = QTableWidgetItem(sector['热点等级'])
                    if '超级' in sector['热点等级']:
                        level_item.setForeground(QColor("red"))
                    elif '强势' in sector['热点等级']:
                        level_item.setForeground(QColor("orange"))
                    elif '一般' in sector['热点等级']:
                        level_item.setForeground(QColor("blue"))
                    else:
                        level_item.setForeground(QColor("gray"))
                    self.sector_table.setItem(i, 6, level_item)

            # 更新龙头股表格
            if hasattr(self, 'leading_stocks'):
                self.leading_table.setRowCount(len(self.leading_stocks))
                for i, stock in enumerate(self.leading_stocks):
                    self.leading_table.setItem(
                        i, 0, QTableWidgetItem(stock['股票代码']))
                    self.leading_table.setItem(
                        i, 1, QTableWidgetItem(stock['股票名称']))
                    self.leading_table.setItem(
                        i, 2, QTableWidgetItem(stock['所属板块']))

                    # 涨跌幅带颜色显示
                    gain_item = QTableWidgetItem(stock['涨跌幅'])
                    if '+' in stock['涨跌幅']:
                        gain_item.setForeground(QColor("red"))
                    else:
                        gain_item.setForeground(QColor("green"))
                    self.leading_table.setItem(i, 3, gain_item)

                    self.leading_table.setItem(
                        i, 4, QTableWidgetItem(stock['成交量比']))
                    self.leading_table.setItem(
                        i, 5, QTableWidgetItem(stock['龙头指数']))
                    self.leading_table.setItem(
                        i, 6, QTableWidgetItem(stock['市值']))
                    self.leading_table.setItem(
                        i, 7, QTableWidgetItem(stock['地位']))

            # 更新主题机会表格
            if hasattr(self, 'theme_opportunities'):
                self.theme_table.setRowCount(len(self.theme_opportunities))
                for i, theme in enumerate(self.theme_opportunities):
                    self.theme_table.setItem(
                        i, 0, QTableWidgetItem(theme['主题名称']))
                    self.theme_table.setItem(
                        i, 1, QTableWidgetItem(theme['热度评分']))
                    self.theme_table.setItem(
                        i, 2, QTableWidgetItem(theme['相关股票数']))

                    # 平均涨幅带颜色显示
                    gain_item = QTableWidgetItem(theme['平均涨幅'])
                    if '+' in theme['平均涨幅']:
                        gain_item.setForeground(QColor("red"))
                    else:
                        gain_item.setForeground(QColor("green"))
                    self.theme_table.setItem(i, 3, gain_item)

                    self.theme_table.setItem(
                        i, 4, QTableWidgetItem(theme['资金关注度']))

                    # 投资机会带颜色显示
                    opp_item = QTableWidgetItem(theme['投资机会'])
                    if '强烈推荐' in theme['投资机会']:
                        opp_item.setForeground(QColor("red"))
                    elif '值得关注' in theme['投资机会']:
                        opp_item.setForeground(QColor("orange"))
                    elif '谨慎观望' in theme['投资机会']:
                        opp_item.setForeground(QColor("blue"))
                    else:
                        opp_item.setForeground(QColor("gray"))
                    self.theme_table.setItem(i, 5, opp_item)

            # 更新资金流向表格
            if hasattr(self, 'capital_flow'):
                self.flow_table.setRowCount(len(self.capital_flow))
                for i, flow in enumerate(self.capital_flow):
                    # R254-P2: 估算数据显式标注 "（估算）" (板块名称后缀 + 置灰)
                    is_estimated = flow.get('数据来源') == '估算'
                    name_item = QTableWidgetItem(
                        f"{flow['板块名称']}（估算）" if is_estimated else flow['板块名称'])
                    if is_estimated:
                        name_item.setForeground(QColor("gray"))
                    self.flow_table.setItem(i, 0, name_item)

                    # 资金流入带颜色显示
                    main_item = QTableWidgetItem(flow['主力净流入'])
                    if '万' in flow['主力净流入'] and not flow['主力净流入'].startswith('-'):
                        main_item.setForeground(QColor("red"))
                    else:
                        main_item.setForeground(QColor("green"))
                    self.flow_table.setItem(i, 1, main_item)

                    retail_item = QTableWidgetItem(flow['散户净流入'])
                    if '万' in flow['散户净流入'] and not flow['散户净流入'].startswith('-'):
                        retail_item.setForeground(QColor("red"))
                    else:
                        retail_item.setForeground(QColor("green"))
                    self.flow_table.setItem(i, 2, retail_item)

                    total_item = QTableWidgetItem(flow['总净流入'])
                    if '万' in flow['总净流入'] and not flow['总净流入'].startswith('-'):
                        total_item.setForeground(QColor("red"))
                    else:
                        total_item.setForeground(QColor("green"))
                    self.flow_table.setItem(i, 3, total_item)

                    self.flow_table.setItem(
                        i, 4, QTableWidgetItem(flow['流入强度']))
                    self.flow_table.setItem(
                        i, 5, QTableWidgetItem(flow['资金偏好']))

            # 调整列宽
            self.sector_table.resizeColumnsToContents()
            self.leading_table.resizeColumnsToContents()
            self.theme_table.resizeColumnsToContents()
            self.flow_table.resizeColumnsToContents()

        except Exception as e:
            logger.error(f"更新热点分析显示失败: {str(e)}")

    def update_hotspot_statistics(self):
        """更新热点分析统计"""
        try:
            # 统计热点数量
            hotspot_count = len([s for s in self.sector_rankings if '热点' in s.get(
                '热点等级', '')]) if hasattr(self, 'sector_rankings') else 0
            leading_count = len(self.leading_stocks) if hasattr(
                self, 'leading_stocks') else 0
            theme_count = len(self.theme_opportunities) if hasattr(
                self, 'theme_opportunities') else 0

            # 计算市场热度
            if hotspot_count >= 8:
                market_heat = "火热"
                heat_color = "#dc3545"
            elif hotspot_count >= 5:
                market_heat = "活跃"
                heat_color = "#fd7e14"
            elif hotspot_count >= 3:
                market_heat = "中等"
                heat_color = "#ffc107"
            else:
                market_heat = "冷清"
                heat_color = "#6c757d"

            # 更新显示
            self.hotspot_count_label.setText(str(hotspot_count))
            self.leading_count_label.setText(str(leading_count))
            self.theme_count_label.setText(str(theme_count))
            self.market_heat_label.setText(market_heat)
            self.market_heat_label.setStyleSheet(
                f"QLabel {{ font-size: 18px; font-weight: bold; color: {heat_color}; }}")

            # 更新统计数据
            self.hotspot_statistics = {
                'hotspot_sectors': hotspot_count,
                'leading_stocks': leading_count,
                'theme_opportunities': theme_count,
                'market_heat': market_heat,
                'filter_stats': getattr(self, 'hotspot_filter_stats', {}),
                'not_implemented': ['sector_rotation', 'hotspot_persistence'],
            }

        except Exception as e:
            logger.error(f"更新热点分析统计失败: {str(e)}")
            self.hotspot_statistics = {}
            for _attr in ('hotspot_count_label','leading_count_label',
                          'theme_count_label','market_heat_label'):
                _lab = getattr(self, _attr, None)
                if _lab is not None:
                    try: _lab.setText("--")
                    except Exception: pass

    def clear_hotspot(self):
        """清除热点分析结果"""
        self.hotspot_results = []
        self.hotspot_statistics = {}
        self.sector_rankings = []
        self.leading_stocks = []
        self.theme_opportunities = []

        self.sector_table.setRowCount(0)
        self.leading_table.setRowCount(0)
        self.theme_table.setRowCount(0)
        self.flow_table.setRowCount(0)

        self.hotspot_count_label.setText("0")
        self.leading_count_label.setText("0")
        self.theme_count_label.setText("0")
        self.market_heat_label.setText("--")
        self.market_heat_label.setStyleSheet(
            "QLabel { font-size: 18px; font-weight: bold; color: #ffc107; }")

    def export_hotspot_analysis(self):
        """导出热点分析结果"""
        try:
            if not any([
                hasattr(self, 'sector_rankings') and self.sector_rankings,
                hasattr(self, 'leading_stocks') and self.leading_stocks,
                hasattr(self, 'theme_opportunities') and self.theme_opportunities
            ]):
                QMessageBox.warning(self, "警告", "没有可导出的热点分析数据")
                return

            # 获取保存文件路径
            from PyQt5.QtWidgets import QFileDialog
            filename, _ = QFileDialog.getSaveFileName(
                self, "导出热点分析数据", f"hotspot_analysis_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json",
                "JSON files (*.json)")

            if not filename:
                return

            # 导出数据
            export_data = {
                'export_time': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                'data_type': '热点分析',
                'statistics': self.hotspot_statistics,
                'sector_rankings': self.sector_rankings if hasattr(self, 'sector_rankings') else [],
                'leading_stocks': self.leading_stocks if hasattr(self, 'leading_stocks') else [],
                'theme_opportunities': self.theme_opportunities if hasattr(self, 'theme_opportunities') else [],
                'capital_flow': self.capital_flow if hasattr(self, 'capital_flow') else []
            }

            import json
            with open(filename, 'w', encoding='utf-8') as jsonfile:
                json.dump(export_data, jsonfile, ensure_ascii=False, indent=2)

            QMessageBox.information(self, "成功", f"热点分析数据已导出到: {filename}")

        except Exception as e:
            show_user_error(self, "错误", e, context='导出失败:', level='critical')

    def refresh_data(self):
        """刷新数据"""
        self.analyze_hotspot()

    def clear_data(self):
        """清除数据"""
        self.clear_hotspot()
