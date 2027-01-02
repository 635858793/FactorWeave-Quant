import numpy as np
import pandas as pd
from PyQt5.QtWidgets import *
from PyQt5.QtCore import Qt, QTimer, QThread, pyqtSignal, QMutex, QMutexLocker
from PyQt5.QtGui import QColor, QPalette, QPainter, QFont
from PyQt5.QtChart import QChart, QChartView, QLineSeries, QBarSeries, QBarSet
import matplotlib.pyplot as plt
from matplotlib.backends.backend_qt5agg import FigureCanvasQTAgg as FigureCanvas
from matplotlib.figure import Figure
import seaborn as sns
import time
import os
from loguru import logger
from datetime import datetime, timedelta
from typing import Optional, Dict, Any
from concurrent.futures import ThreadPoolExecutor

from core.stock_screener import StockScreener
from core.services.unified_data_manager import UnifiedDataManager, get_unified_data_manager
from components.stock_screener import StockScreenerWidget
from pylab import mpl
from gui.workflows.simplified_import_workflow import TemplateManager
from utils.config_manager import ConfigManager
from gui.widgets.analysis_tabs.base_tab import BaseAnalysisTab

# 使用统一的matplotlib中文字体配置
try:
    from utils.matplotlib_font_config import configure_matplotlib_chinese_font
    configure_matplotlib_chinese_font(font_size=12)
except ImportError:
    # 后备配置
    mpl.rcParams["font.sans-serif"] = ["SimHei"]
    mpl.rcParams["axes.unicode_minus"] = False
    mpl.rcParams["font.size"] = 12

# 设置Qt全局字体
QApplication.setFont(QFont("Microsoft YaHei", 10))


class FlowDataCalculationWorker(QThread):
    """资金流数据计算工作线程"""

    # 信号定义
    industry_flow_calculated = pyqtSignal(dict)  # 行业资金流计算完成
    concept_flow_calculated = pyqtSignal(dict)   # 概念资金流计算完成
    main_force_calculated = pyqtSignal(dict)     # 主力资金分析计算完成
    north_flow_calculated = pyqtSignal(dict)     # 北向资金流计算完成
    calculation_error = pyqtSignal(str)          # 计算错误
    calculation_progress = pyqtSignal(int, str)  # 计算进度

    def __init__(self, calculation_type: str, data: dict, parent=None):
        super().__init__(parent)
        self.calculation_type = calculation_type
        self.data = data
        self._mutex = QMutex()

    def run(self):
        """运行数据计算"""
        try:
            with QMutexLocker(self._mutex):
                if self.calculation_type == "industry_flow":
                    result = self._calculate_industry_flow()
                    self.industry_flow_calculated.emit(result)
                elif self.calculation_type == "concept_flow":
                    result = self._calculate_concept_flow()
                    self.concept_flow_calculated.emit(result)
                elif self.calculation_type == "main_force":
                    result = self._calculate_main_force_analysis()
                    self.main_force_calculated.emit(result)
                elif self.calculation_type == "north_flow":
                    result = self._calculate_north_flow()
                    self.north_flow_calculated.emit(result)

        except Exception as e:
            self.calculation_error.emit(f"{self.calculation_type}计算失败: {str(e)}")

    def _calculate_industry_flow(self) -> dict:
        """计算行业资金流向数据"""
        self.calculation_progress.emit(10, "正在获取行业数据...")

        real_data = self._try_get_real_sector_flow("industry")

        if real_data is not None:
            self.calculation_progress.emit(100, "行业数据获取完成(真实数据)")
            return real_data

        self.calculation_progress.emit(100, "行业数据不可用")
        logger.warning("行业资金流: 无法获取真实数据，不生成模拟数据。请检查 SectorFundFlowService 数据源配置。")

        return {
            'table_data': {
                'industries': [],
                'inflows': np.array([]),
                'outflows': np.array([]),
                'net_flows': np.array([]),
                'strengths': np.array([]),
                'sorted_indices': np.array([])
            },
            'chart_data': {
                'industries': [],
                'net_flows': []
            }
        }

    def _calculate_concept_flow(self) -> dict:
        """计算概念资金流向数据"""
        self.calculation_progress.emit(10, "正在获取概念数据...")

        real_data = self._try_get_real_sector_flow("concept")

        if real_data is not None:
            self.calculation_progress.emit(100, "概念数据获取完成(真实数据)")
            return real_data

        self.calculation_progress.emit(100, "概念数据不可用")
        logger.warning("概念资金流: 无法获取真实数据，不生成模拟数据。请检查 SectorFundFlowService 数据源配置。")

        return {
            'table_data': {
                'concepts': [],
                'inflows': np.array([]),
                'outflows': np.array([]),
                'net_flows': np.array([]),
                'strengths': np.array([]),
                'sorted_indices': np.array([])
            },
            'chart_data': {
                'concepts': [],
                'net_flows': []
            }
        }

    def _calculate_main_force_analysis(self) -> dict:
        self.calculation_progress.emit(20, "正在获取主力资金数据...")

        real_data = self._try_get_real_main_force()
        if real_data is not None:
            self.calculation_progress.emit(100, "主力资金分析完成(真实数据)")
            return real_data

        self.calculation_progress.emit(100, "主力资金数据不可用")
        logger.warning("主力资金分析: 无法获取真实数据，不生成模拟数据。请检查主力资金数据源配置。")

        return {
            'flow_data': {
                'dates': pd.DatetimeIndex([]),
                'flow': np.array([])
            },
            'size_data': {
                'sizes': [],
                'values': np.array([])
            },
            'activity_data': {
                'data': np.zeros((0, 5)),
                'times': [],
                'types': []
            }
        }

    def _calculate_north_flow(self) -> dict:
        self.calculation_progress.emit(30, "正在获取北向资金数据...")

        real_data = self._try_get_real_north_flow()
        if real_data is not None:
            self.calculation_progress.emit(100, "北向资金数据获取完成(真实数据)")
            return real_data

        self.calculation_progress.emit(100, "北向资金数据不可用")
        logger.warning("北向资金流: 无法获取真实数据，不生成模拟数据。请检查北向资金数据源配置。")

        return {
            'dates': pd.DatetimeIndex([]),
            'inflows': np.array([]),
            'outflows': np.array([])
        }

    def _try_get_real_sector_flow(self, flow_type: str) -> Optional[dict]:
        """尝试从真实数据源获取板块资金流数据"""
        try:
            from core.services.sector_fund_flow_service import SectorFundFlowService
            from core.services.unified_data_manager import get_unified_data_manager

            data_manager = get_unified_data_manager()
            if data_manager and hasattr(data_manager, 'get_sector_fund_flow_ranking'):
                try:
                    ranking_data = data_manager.get_sector_fund_flow_ranking()
                    if ranking_data is not None and not ranking_data.empty:
                        return self._convert_ranking_to_flow_result(flow_type, ranking_data)
                except Exception as e:
                    logger.debug(f"UnifiedDataManager.get_sector_fund_flow_ranking 失败: {e}")

            try:
                sector_service = SectorFundFlowService(data_manager=data_manager)
                if hasattr(sector_service, 'get_sector_flow_data'):
                    flow_data = sector_service.get_sector_flow_data()
                    if flow_data:
                        return self._convert_ranking_to_flow_result(flow_type, pd.DataFrame(flow_data))
            except Exception as e:
                logger.debug(f"SectorFundFlowService 获取数据失败: {e}")

        except ImportError:
            logger.debug("SectorFundFlowService 模块不可用")
        except Exception as e:
            logger.debug(f"尝试获取真实板块资金流数据失败: {e}")

        return None

    # 精确列名白名单:子串匹配会让别名列互相覆盖取末值
    _FLOW_ALIASES = {
        'industry': {
            'name': ('sector_name', 'industry_name', '行业名称', '行业',
                     '板块名称', '板块', 'name', '名称'),
            'net': ('main_net_inflow', 'net_inflow', '主力净流入',
                    '净流入', '净流入额'),
            'inflow': ('inflow', 'main_inflow', '资金流入', '主力流入', '流入'),
            'outflow': ('outflow', 'main_outflow', '资金流出', '主力流出', '流出'),
        },
        'concept': {
            'name': ('concept_name', '概念名称', '概念', 'sector_name',
                     '板块名称', '板块', 'name', '名称'),
            'net': ('main_net_inflow', 'net_inflow', '主力净流入',
                    '净流入', '净流入额'),
            'inflow': ('inflow', 'main_inflow', '资金流入', '主力流入', '流入'),
            'outflow': ('outflow', 'main_outflow', '资金流出', '主力流出', '流出'),
        },
    }
    _FLOW_TYPE_COLS = ('flow_type', 'sector_type', '板块类型', '类型', 'type')
    _FLOW_TYPE_VALUES = {'industry': 'industry', '行业': 'industry',
                         'sector': 'industry', 'concept': 'concept',
                         '概念': 'concept'}

    @classmethod
    def _flow_type_filter(cls, flow_type, df):
        """按 flow_type 分源:有类型列/attrs 只留匹配行;无类型证据时
        板块排行仅作行业口径,概念不得同源冒充。返过滤后 df 或 None。"""
        for _col in cls._FLOW_TYPE_COLS:
            if _col in df.columns:
                _norm = df[_col].astype(str).str.strip().str.lower().map(
                    lambda v: cls._FLOW_TYPE_VALUES.get(v))
                _keep = _norm == flow_type
                if not _keep.any():
                    logger.warning(
                        f"资金流类型列 {_col} 无 {flow_type} 行,拒绝同源冒充")
                    return None
                return df[_keep]
        _attr = str((getattr(df, 'attrs', {}) or {}).get('flow_type', '')
                    ).strip().lower()
        if _attr:
            if cls._FLOW_TYPE_VALUES.get(_attr) != flow_type:
                logger.warning(f"资金流 attrs flow_type={_attr} 与 {flow_type} 不符,拒绝")
                return None
            return df
        if flow_type != 'industry':
            logger.warning("概念资金流无类型证据,拒绝用行业/板块排行同源冒充")
            return None
        return df

    @classmethod
    def _pick_alias_col(cls, df, candidates, numeric=False):
        """白名单精确取列;多别名并存且值冲突整批拒绝(返 False)。"""
        _present = [c for c in candidates if c in df.columns]
        if not _present:
            return None
        if df.columns.duplicated().any() and any(
                list(df.columns).count(c) > 1 for c in _present):
            return False
        _first = _present[0]
        for _other in _present[1:]:
            if numeric:
                _a = pd.to_numeric(df[_first], errors='coerce')
                _b = pd.to_numeric(df[_other], errors='coerce')
                _both = _a.notna() & _b.notna()
                if (_a[_both] != _b[_both]).any() or \
                        (_a.isna() != _b.isna()).any():
                    return False
            elif (df[_first].astype(str) != df[_other].astype(str)).any():
                return False
        return _first

    def _convert_ranking_to_flow_result(self, flow_type: str, df: pd.DataFrame) -> Optional[dict]:
        """将真实板块资金流排名数据转换为统一格式(分源+别名冲突拒绝)"""
        try:
            if flow_type not in self._FLOW_ALIASES or df is None or df.empty:
                return None
            df = self._flow_type_filter(flow_type, df)
            if df is None or df.empty:
                return None
            _alias = self._FLOW_ALIASES[flow_type]
            name_col = self._pick_alias_col(df, _alias['name'])
            net_inflow_col = self._pick_alias_col(df, _alias['net'], numeric=True)
            inflow_col = self._pick_alias_col(df, _alias['inflow'], numeric=True)
            outflow_col = self._pick_alias_col(df, _alias['outflow'], numeric=True)
            if name_col is False or net_inflow_col is False or \
                    inflow_col is False or outflow_col is False:
                logger.warning(f"资金流别名列冲突整批拒绝: {list(df.columns)}")
                return None
            if name_col is None or net_inflow_col is None:
                logger.debug(f"真实数据列格式不匹配，可用列: {list(df.columns)}")
                return None

            df = df.copy()
            df = df.sort_values(net_inflow_col, ascending=False)
            top10 = df.head(10)

            names = top10[name_col].tolist()
            net_flows_raw = pd.to_numeric(top10[net_inflow_col], errors='coerce')  # NaN保留不填0冒充零流入

            inflows_raw = pd.to_numeric(top10[inflow_col], errors='coerce') if inflow_col else pd.Series([float('nan')]*len(top10),index=top10.index)
            outflows_raw = pd.to_numeric(top10[outflow_col], errors='coerce') if outflow_col else pd.Series([float('nan')]*len(top10),index=top10.index)

            net_flows_arr = net_flows_raw.values
            inflows_arr = np.array(inflows_raw) if hasattr(inflows_raw, 'values') else np.array(inflows_raw)
            outflows_arr = np.array(outflows_raw) if hasattr(outflows_raw, 'values') else np.array(outflows_raw)

            _finite = net_flows_arr[np.isfinite(net_flows_arr)] if len(net_flows_arr) else net_flows_arr
            max_abs_flow = max(abs(_finite).max(), 1.0) if len(_finite) else 1.0
            strengths_arr = np.abs(net_flows_arr) / max_abs_flow * 100

            sorted_indices = np.argsort(-net_flows_arr)

            top5_idx = sorted_indices[:5]
            top5_names = [names[i] for i in top5_idx]
            top5_net_flows = [net_flows_arr[i] for i in top5_idx]

            key = 'industries' if flow_type == 'industry' else 'concepts'

            return {
                'flow_type': flow_type,
                'table_data': {
                    key: names,
                    'inflows': inflows_arr,
                    'outflows': outflows_arr,
                    'net_flows': net_flows_arr,
                    'strengths': strengths_arr,
                    'sorted_indices': sorted_indices
                },
                'chart_data': {
                    key: top5_names,
                    'net_flows': top5_net_flows
                }
            }
        except Exception as e:
            logger.debug(f"转换板块资金流数据失败: {e}")
            return None

    def _try_get_real_main_force(self) -> Optional[dict]:
        try:
            data_manager = get_unified_data_manager()
            if data_manager and hasattr(data_manager, 'get_fund_flow'):
                fund_flow_data = data_manager.get_fund_flow()
                if fund_flow_data and 'main_fund_flow' in fund_flow_data and not fund_flow_data['main_fund_flow'].empty:
                    main_df = fund_flow_data['main_fund_flow']
                    if 'date' in main_df.columns and 'net_inflow' in main_df.columns:
                        dates = pd.to_datetime(main_df['date'])
                        flow = pd.to_numeric(main_df['net_inflow'], errors='coerce').values
                        sizes = []
                        values = np.array([])
                        return {
                            'flow_data': {
                                'dates': dates,
                                'flow': flow
                            },
                            'size_data': {
                                'sizes': sizes,
                                'values': values
                            },
                            'activity_data': {
                                'data': np.zeros((0, 5)),
                                'times': [],
                                'types': []
                            }
                        }
        except ImportError:
            logger.debug("主力资金数据模块不可用")
        except Exception as e:
            logger.debug(f"尝试获取真实主力资金数据失败: {e}")
        return None

    def _try_get_real_north_flow(self) -> Optional[dict]:
        try:
            data_manager = get_unified_data_manager()
            if data_manager and hasattr(data_manager, 'get_fund_flow'):
                fund_flow_data = data_manager.get_fund_flow()
                if fund_flow_data and 'north_flow' in fund_flow_data and not fund_flow_data['north_flow'].empty:
                    north_df = fund_flow_data['north_flow']
                    date_col = 'date' if 'date' in north_df.columns else None
                    if date_col is None:
                        for col in north_df.columns:
                            if 'date' in str(col).lower() or '日期' in str(col):
                                date_col = col
                                break
                    inflow_col = 'inflow' if 'inflow' in north_df.columns else None
                    outflow_col = 'outflow' if 'outflow' in north_df.columns else None
                    if date_col is not None and inflow_col is not None and outflow_col is not None:
                        dates = pd.to_datetime(north_df[date_col])
                        inflows = pd.to_numeric(north_df[inflow_col], errors='coerce').values
                        outflows = pd.to_numeric(north_df[outflow_col], errors='coerce').values
                        return {
                            'dates': dates,
                            'inflows': inflows,
                            'outflows': outflows
                        }
            if data_manager and hasattr(data_manager, 'get_asset_data'):
                import sys
                try:
                    from core.plugin_types import AssetType, DataType
                    north_data = data_manager.get_asset_data(
                        symbol="NORTH_FLOW",
                        asset_type=AssetType.INDEX,
                        data_type=DataType.FUND_FLOW,
                        period='D'
                    )
                    if north_data is not None and not north_data.empty:
                        dates = pd.to_datetime(north_data.index)
                        if 'inflow' not in north_data.columns or 'outflow' not in north_data.columns:
                            return None
                        inflows = pd.to_numeric(north_data['inflow'], errors='coerce').values
                        outflows = pd.to_numeric(north_data['outflow'], errors='coerce').values
                        return {
                            'dates': dates,
                            'inflows': inflows,
                            'outflows': outflows
                        }
                except Exception:
                    pass
        except ImportError:
            logger.debug("北向资金数据模块不可用")
        except Exception as e:
            logger.debug(f"尝试获取真实北向资金数据失败: {e}")
        return None


class ChartRenderingWorker(QThread):
    """图表渲染工作线程"""

    chart_rendered = pyqtSignal(str, object)  # 图表类型，渲染结果
    rendering_error = pyqtSignal(str)
    rendering_progress = pyqtSignal(int, str)

    def __init__(self, chart_type: str, data: dict, figure: Figure, parent=None):
        super().__init__(parent)
        self.chart_type = chart_type
        self.data = data
        self.figure = figure
        self._mutex = QMutex()

    def run(self):
        """运行图表渲染"""
        try:
            with QMutexLocker(self._mutex):
                if self.chart_type == "industry_chart":
                    self._render_industry_chart()
                elif self.chart_type == "concept_chart":
                    self._render_concept_chart()
                elif self.chart_type == "main_force_chart":
                    self._render_main_force_chart()

                self.chart_rendered.emit(self.chart_type, None)

        except Exception as e:
            self.rendering_error.emit(f"{self.chart_type}渲染失败: {str(e)}")

    def _render_industry_chart(self):
        """渲染行业资金流图表"""
        self.rendering_progress.emit(20, "正在清理图表...")
        self.figure.clear()

        self.rendering_progress.emit(50, "正在绘制图表...")
        ax = self.figure.add_subplot(111)

        chart_data = self.data['chart_data']
        industries = chart_data['industries']
        net_flows = chart_data['net_flows']

        # 绘制水平条形图
        bars = ax.barh(industries, net_flows)

        # 设置条形图颜色
        for i, bar in enumerate(bars):
            bar.set_color('#4CAF50' if net_flows[i] >= 0 else '#F44336')

        # 添加数值标签
        for i, v in enumerate(net_flows):
            ax.text(v + (1 if v >= 0 else -1), i, f'{v:.1f}亿',
                    va='center', ha='left' if v >= 0 else 'right')

        self.rendering_progress.emit(80, "正在添加统计信息...")

        # 添加统计信息
        table_data = self.data['table_data']
        net_flows_full = table_data['net_flows']
        net_max = net_flows_full.max()
        net_min = net_flows_full.min()
        net_mean = net_flows_full.mean()
        net_sum = net_flows_full.sum()

        ax.text(0.5, 1.05, f"净流入  最大: {net_max:.3f}亿  最小: {net_min:.3f}亿  均值: {net_mean:.3f}亿  合计: {net_sum:.3f}亿",
                transform=ax.transAxes, ha='center', va='bottom', fontsize=11, color='#1976d2')

        ax.set_title('行业资金流向TOP5')
        ax.grid(True, alpha=0.3)

        self.rendering_progress.emit(100, "图表渲染完成")
        self.figure.tight_layout()

    def _render_concept_chart(self):
        """渲染概念资金流图表"""
        self.rendering_progress.emit(20, "正在清理图表...")
        self.figure.clear()

        self.rendering_progress.emit(50, "正在绘制图表...")
        ax = self.figure.add_subplot(111)

        chart_data = self.data['chart_data']
        concepts = chart_data['concepts']
        net_flows = chart_data['net_flows']

        # 绘制水平条形图
        bars = ax.barh(concepts, net_flows)

        # 设置条形图颜色
        for i, bar in enumerate(bars):
            bar.set_color('#4CAF50' if net_flows[i] >= 0 else '#F44336')

        # 添加数值标签
        for i, v in enumerate(net_flows):
            ax.text(v + (1 if v >= 0 else -1), i, f'{v:.1f}亿',
                    va='center', ha='left' if v >= 0 else 'right')

        self.rendering_progress.emit(80, "正在添加统计信息...")

        # 添加统计信息
        table_data = self.data['table_data']
        net_flows_full = table_data['net_flows']
        net_max = net_flows_full.max()
        net_min = net_flows_full.min()
        net_mean = net_flows_full.mean()
        net_sum = net_flows_full.sum()

        ax.text(0.5, 1.05, f"净流入  最大: {net_max:.3f}亿  最小: {net_min:.3f}亿  均值: {net_mean:.3f}亿  合计: {net_sum:.3f}亿",
                transform=ax.transAxes, ha='center', va='bottom', fontsize=11, color='#1976d2')

        ax.set_title('概念资金流向TOP5')
        ax.grid(True, alpha=0.3)

        self.rendering_progress.emit(100, "图表渲染完成")
        self.figure.tight_layout()

    def _render_main_force_chart(self):
        """渲染主力资金分析图表"""
        self.rendering_progress.emit(10, "正在清理图表...")
        self.figure.clear()

        self.rendering_progress.emit(30, "正在创建图表布局...")
        gs = self.figure.add_gridspec(1, 3)
        ax1 = self.figure.add_subplot(gs[0])  # 主力净流入
        ax2 = self.figure.add_subplot(gs[1])  # 资金规模分布
        ax3 = self.figure.add_subplot(gs[2])  # 主力活跃度

        # 1. 主力净流入趋势
        self.rendering_progress.emit(50, "正在绘制主力净流入...")
        flow_data = self.data['flow_data']
        dates = flow_data['dates']
        main_force_flow = flow_data['flow']

        bars = ax1.bar(dates, main_force_flow)
        for i, bar in enumerate(bars):
            bar.set_color('#4CAF50' if main_force_flow[i] >= 0 else '#F44336')

        ax1.set_title('主力净流入趋势')
        ax1.tick_params(axis='x', rotation=45)

        # 添加统计信息
        mf_max = main_force_flow.max()
        mf_min = main_force_flow.min()
        mf_mean = main_force_flow.mean()
        mf_sum = main_force_flow.sum()
        ax1.text(0.5, 1.05, f"最大: {mf_max:.3f}  最小: {mf_min:.3f}  均值: {mf_mean:.3f}  合计: {mf_sum:.3f}",
                 transform=ax1.transAxes, ha='center', va='bottom', fontsize=11, color='#1976d2')

        # 2. 资金规模分布
        self.rendering_progress.emit(70, "正在绘制资金规模分布...")
        size_data = self.data['size_data']
        sizes = size_data['sizes']
        values = size_data['values']
        colors = ['#2196F3', '#4CAF50', '#FFC107', '#FF5722']

        ax2.pie(values, labels=sizes, colors=colors, autopct='%1.1f%%')
        ax2.set_title('资金规模分布')

        # 添加总金额
        total_value = values.sum()
        ax2.text(0.5, 1.08, f"总金额: {total_value:.3f}", transform=ax2.transAxes,
                 ha='center', va='bottom', fontsize=11, color='#2196F3')

        # 3. 主力活跃度热力图
        self.rendering_progress.emit(90, "正在绘制活跃度热力图...")
        activity_data = self.data['activity_data']
        activity_matrix = activity_data['data']
        times = activity_data['times']
        types = activity_data['types']

        sns.heatmap(activity_matrix, annot=True, fmt='.2f', cmap='RdYlGn',
                    xticklabels=times, yticklabels=types, ax=ax3)
        ax3.set_title('主力活跃度分析')

        # 添加均值
        act_mean = activity_matrix.mean()
        ax3.text(0.5, 1.05, f"均值: {act_mean:.3f}", transform=ax3.transAxes,
                 ha='center', va='bottom', fontsize=11, color='#f57c00')

        self.rendering_progress.emit(100, "图表渲染完成")
        self.figure.tight_layout()


class DataUpdateThread(QThread):
    """数据更新线程"""
    data_updated = pyqtSignal(dict)

    def __init__(self, data_manager):
        super().__init__()
        self.data_manager = data_manager
        self._running = True

    def run(self):
        while self._running:
            try:
                data = self._fetch_market_data()
                # 自动补全所有DataFrame中的code字段
                for k, v in data.items():
                    if isinstance(v, pd.DataFrame) and 'code' not in v.columns and hasattr(self.data_manager, 'current_stock'):
                        v = v.copy()
                        v['code'] = getattr(
                            self.data_manager, 'current_stock', None)
                        data[k] = v
                self.data_updated.emit(data)
            except Exception as e:
                logger.error(f"数据更新错误: {e}")
            self.msleep(300000)  # 休眠5分钟

    def _fetch_market_data(self):
        """获取市场数据"""
        return self.data_manager.get_fund_flow()

    def stop(self):
        """停止线程"""
        self._running = False


class FundFlowWidget(BaseAnalysisTab):
    """资金流向分析组件，继承统一分析面板基类"""

    def __init__(self, parent=None, data_manager=None, chart_widget=None):
        super().__init__(parent)  # log_manager已迁移到Loguru
        self.data_manager = data_manager
        self.chart_widget = chart_widget
        self._data_cache = {}
        self._cache_time = {}
        self._custom_indicators = {}
        self._alerts = {}
        self.template_manager = TemplateManager(
            template_dir="templates/fund_flow")
        self.main_layout = QVBoxLayout(self)

        # 异步处理相关属性
        self._calculation_worker = None
        self._rendering_worker = None
        self._thread_pool = ThreadPoolExecutor(os.cpu_count() * 2)
        self._update_mutex = QMutex()

        self.init_ui()

    def init_ui(self):
        """初始化UI - 简化版本，避免阻塞"""
        try:
            # 创建简化的资金流向概览
            self.create_simple_overview(self.main_layout)

            # 创建简化的数据显示区域
            self.create_simple_data_display(self.main_layout)

            # 创建简化的控制按钮
            self.create_simple_controls(self.main_layout)

            # 延迟初始化数据更新，避免阻塞UI创建
            QTimer.singleShot(1000, self.init_data_updates)

        except Exception as e:
            logger.error(f"初始化资金流UI失败: {e}")

    def create_simple_overview(self, layout):
        """创建简化的概览区域"""
        try:
            overview_group = QFrame()
            overview_group.setFrameStyle(QFrame.Box | QFrame.Raised)
            overview_group.setStyleSheet("""
                QFrame {
                    background-color: white;
                    border-radius: 8px;
                    padding: 10px;
                    margin: 5px;
                }
            """)
            overview_layout = QVBoxLayout(overview_group)

            # 标题
            title = QLabel("板块资金流概览")
            title.setStyleSheet("font-size: 16px; font-weight: bold; color: #2c3e50; margin-bottom: 10px;")
            overview_layout.addWidget(title)

            # 简化的指标显示
            indicators_layout = QHBoxLayout()

            # 创建简单的指标卡片
            self.net_inflow_label = QLabel("净流入: 加载中...")
            self.net_inflow_label.setStyleSheet("font-size: 14px; padding: 8px; background-color: #e3f2fd; border-radius: 4px;")
            indicators_layout.addWidget(self.net_inflow_label)

            self.north_flow_label = QLabel("北向资金: 加载中...")
            self.north_flow_label.setStyleSheet("font-size: 14px; padding: 8px; background-color: #f3e5f5; border-radius: 4px;")
            indicators_layout.addWidget(self.north_flow_label)

            self.main_force_label = QLabel("主力资金: 加载中...")
            self.main_force_label.setStyleSheet("font-size: 14px; padding: 8px; background-color: #e8f5e8; border-radius: 4px;")
            indicators_layout.addWidget(self.main_force_label)

            overview_layout.addLayout(indicators_layout)
            layout.addWidget(overview_group)

        except Exception as e:
            logger.error(f" 创建简化概览失败: {e}")

    def create_simple_data_display(self, layout):
        """创建简化的数据显示区域"""
        try:
            data_group = QFrame()
            data_group.setFrameStyle(QFrame.Box | QFrame.Raised)
            data_group.setStyleSheet("""
                QFrame {
                    background-color: white;
                    border-radius: 8px;
                    padding: 10px;
                    margin: 5px;
                }
            """)
            data_layout = QVBoxLayout(data_group)

            # 标题
            title = QLabel("资金流数据")
            title.setStyleSheet("font-size: 16px; font-weight: bold; color: #2c3e50; margin-bottom: 10px;")
            data_layout.addWidget(title)

            # 创建标签页
            self.data_tabs = QTabWidget()

            # 行业资金流标签页
            industry_tab = QWidget()
            industry_layout = QVBoxLayout(industry_tab)
            self.industry_text = QTextEdit()
            self.industry_text.setReadOnly(True)
            self.industry_text.setMaximumHeight(200)
            self.industry_text.setPlainText("行业资金流数据将在加载后显示...")
            industry_layout.addWidget(self.industry_text)
            self.data_tabs.addTab(industry_tab, "行业资金流")

            # 概念资金流标签页
            concept_tab = QWidget()
            concept_layout = QVBoxLayout(concept_tab)
            self.concept_text = QTextEdit()
            self.concept_text.setReadOnly(True)
            self.concept_text.setMaximumHeight(200)
            self.concept_text.setPlainText("概念资金流数据将在加载后显示...")
            concept_layout.addWidget(self.concept_text)
            self.data_tabs.addTab(concept_tab, "概念资金流")

            # 主力资金标签页
            main_force_tab = QWidget()
            main_force_layout = QVBoxLayout(main_force_tab)
            self.main_force_text = QTextEdit()
            self.main_force_text.setReadOnly(True)
            self.main_force_text.setMaximumHeight(200)
            self.main_force_text.setPlainText("主力资金数据将在加载后显示...")
            main_force_layout.addWidget(self.main_force_text)
            self.data_tabs.addTab(main_force_tab, "主力资金")

            data_layout.addWidget(self.data_tabs)
            layout.addWidget(data_group)

        except Exception as e:
            logger.error(f" 创建简化数据显示失败: {e}")

    def create_simple_controls(self, layout):
        """创建简化的控制按钮"""
        try:
            controls_group = QFrame()
            controls_group.setFrameStyle(QFrame.Box | QFrame.Raised)
            controls_group.setStyleSheet("""
                QFrame {
                    background-color: white;
                    border-radius: 8px;
                    padding: 10px;
                    margin: 5px;
                }
            """)
            controls_layout = QHBoxLayout(controls_group)

            # 刷新按钮
            self.refresh_btn = QPushButton("刷新数据")
            self.refresh_btn.setStyleSheet("""
                QPushButton {
                    background-color: #4CAF50;
                    color: white;
                    border: none;
                    padding: 8px 16px;
                    border-radius: 4px;
                    font-weight: bold;
                }
                QPushButton:hover {
                    background-color: #45a049;
                }
            """)
            self.refresh_btn.clicked.connect(self.refresh_data_async)
            controls_layout.addWidget(self.refresh_btn)

            # 导出按钮
            self.export_btn = QPushButton("导出数据")
            self.export_btn.setStyleSheet("""
                QPushButton {
                    background-color: #2196F3;
                    color: white;
                    border: none;
                    padding: 8px 16px;
                    border-radius: 4px;
                    font-weight: bold;
                }
                QPushButton:hover {
                    background-color: #1976D2;
                }
            """)
            self.export_btn.clicked.connect(self.export_data_async)
            controls_layout.addWidget(self.export_btn)

            # 状态标签
            self.status_label = QLabel("状态: 就绪")
            self.status_label.setStyleSheet("color: #666; font-size: 12px; padding: 8px;")
            controls_layout.addWidget(self.status_label)

            controls_layout.addStretch()
            layout.addWidget(controls_group)

        except Exception as e:
            logger.error(f" 创建简化控制按钮失败: {e}")

    def init_data_updates(self):
        """延迟初始化数据更新，避免阻塞UI"""
        try:
            logger.info("开始初始化资金流数据更新...")

            # 使用TET框架获取数据
            self.init_tet_data_source()

            # 启动定时更新
            self.update_timer = QTimer()
            self.update_timer.timeout.connect(self.update_data_async)
            self.update_timer.start(300000)  # 5分钟更新一次

            # 立即执行一次数据更新
            QTimer.singleShot(500, self.update_data_async)

        except Exception as e:
            logger.error(f" 初始化数据更新失败: {e}")

    def init_tet_data_source(self):
        """初始化TET数据源"""
        try:
            from core.services.unified_data_manager import UnifiedDataManager, get_unified_data_manager
            from core.services.sector_fund_flow_service import SectorFundFlowService
            from core.containers.service_container import get_service_container
            from utils.manager_factory import get_manager_factory, get_data_manager

            # 获取管理器工厂
            self.manager_factory = get_manager_factory()

            # 获取数据管理器
            self.data_manager = get_data_manager()

            # 尝试从服务容器获取服务
            container = get_service_container()
            if container:
                try:
                    self.unified_data_manager = container.resolve(UnifiedDataManager)
                    self.sector_fund_flow_service = container.resolve(SectorFundFlowService)
                    logger.info("从服务容器获取TET数据源成功")
                except Exception as e:
                    logger.error(f" 从服务容器获取服务失败: {e}")
                    # 降级到直接实例化
                    self.unified_data_manager = get_unified_data_manager()
                    self.sector_fund_flow_service = SectorFundFlowService()
                    logger.info("直接实例化TET数据源")
            else:
                # 直接实例化
                self.unified_data_manager = get_unified_data_manager()
                self.sector_fund_flow_service = SectorFundFlowService()
                logger.info("直接实例化TET数据源")

        except Exception as e:
            logger.error(f" 初始化TET数据源失败: {e}")
            self.unified_data_manager = None
            self.sector_fund_flow_service = None
            self.manager_factory = None
            self.data_manager = None

    def _get_fund_flow_data_via_tet(self) -> dict:
        """通过TET框架获取资金流数据"""
        try:
            # 优先使用数据管理器获取数据
            if self.data_manager and hasattr(self.data_manager, 'get_fund_flow'):
                try:
                    data = self.data_manager.get_fund_flow()
                    if data:
                        return self._process_data_manager_result(data)
                except Exception as e:
                    logger.error(f" 数据管理器获取资金流数据失败: {e}")

            # 使用TET框架获取数据
            if self.unified_data_manager:
                try:
                    from core.plugin_types import AssetType, DataType

                    # 获取板块资金流数据
                    sector_data = self.unified_data_manager.get_asset_data(
                        symbol="SECTOR_FLOW",
                        asset_type=AssetType.SECTOR,
                        data_type=DataType.FUND_FLOW,
                        period='D'
                    )

                    # 获取北向资金数据
                    north_data = self.unified_data_manager.get_asset_data(
                        symbol="NORTH_FLOW",
                        asset_type=AssetType.INDEX,
                        data_type=DataType.FUND_FLOW,
                        period='D'
                    )

                    return {
                        'sector_flow': sector_data if sector_data is not None else pd.DataFrame(),
                        'north_flow': north_data if north_data is not None else pd.DataFrame(),
                        'timestamp': datetime.now(),
                        'source': 'TET_Framework'
                    }
                except Exception as e:
                    logger.error(f" TET框架获取数据失败: {e}")

            # 降级到模拟数据
            return self._get_fallback_fund_flow_data()

        except Exception as e:
            logger.error(f" 获取资金流数据失败: {e}")
            return self._get_fallback_fund_flow_data()

    def _process_data_manager_result(self, data) -> dict:
        """处理数据管理器返回的结果"""
        try:
            processed_data = {}

            # 处理板块资金流数据
            if 'sector_flow_rank' in data and not data['sector_flow_rank'].empty:
                sector_df = data['sector_flow_rank']
                processed_data['industry_flow'] = sector_df
                logger.info(f" 获取板块资金流数据: {len(sector_df)} 条记录")

            # 处理北向资金数据
            if 'market_fund_flow' in data and not data['market_fund_flow'].empty:
                market_df = data['market_fund_flow']
                processed_data['north_flow'] = market_df
                logger.info(f" 获取北向资金数据: {len(market_df)} 条记录")

            # 处理主力资金数据
            if 'main_fund_flow' in data and not data['main_fund_flow'].empty:
                main_df = data['main_fund_flow']
                processed_data['main_flow'] = main_df  # 主力资金≠概念资金流,不冒充
                logger.info(f" 获取主力资金数据: {len(main_df)} 条记录")

            processed_data['timestamp'] = datetime.now()
            _has = any(isinstance(v, pd.DataFrame) and not v.empty for v in processed_data.values())
            processed_data['source'] = 'DataManager' if _has else 'No_Data_Available'

            return processed_data

        except Exception as e:
            logger.error(f" 处理数据管理器结果失败: {e}")
            return self._get_fallback_fund_flow_data()

    def _perform_data_refresh(self):
        """执行数据刷新"""
        try:
            logger.info("开始执行数据刷新...")

            # 获取资金流数据
            fund_flow_data = self._get_fund_flow_data_via_tet()

            if fund_flow_data and fund_flow_data.get('source') not in ('Fallback', 'No_Data_Available', None) and any(isinstance(v, pd.DataFrame) and not v.empty for v in fund_flow_data.values()):
                # 更新UI显示
                self._update_ui_with_data(fund_flow_data)
                if hasattr(self, 'status_label'):
                    self.status_label.setText("状态: 数据更新完成")
                logger.info("数据刷新完成")
            else:
                if hasattr(self, 'status_label'):
                    self.status_label.setText("状态: 未获取到有效数据")
                logger.info("未获取到有效数据")

        except Exception as e:
            logger.error(f" 执行数据刷新失败: {e}")
            if hasattr(self, 'status_label'):
                self.status_label.setText(f"状态: 刷新失败 - {str(e)}")
        finally:
            if hasattr(self, 'refresh_btn'):
                self.refresh_btn.setEnabled(True)

    def _get_fallback_fund_flow_data(self) -> dict:
        logger.warning("资金流数据: 无法获取真实数据，不生成模拟数据。请检查数据源配置。")

        return {
            'industry_flow': pd.DataFrame(),
            'concept_flow': pd.DataFrame(),
            'north_flow': pd.DataFrame(),
            'timestamp': datetime.now(),
            'source': 'No_Data_Available'
        }

    def _update_ui_with_data(self, data: dict):
        """使用数据更新UI"""
        try:
            logger.info(f" 开始更新UI，数据源: {data.get('source', 'Unknown')}")

            # 更新概览指标
            self._update_overview_indicators(data)

            # 更新数据显示
            self._update_data_displays(data)

            logger.info("UI更新完成")

        except Exception as e:
            logger.error(f" 更新UI失败: {e}")

    def _update_overview_indicators(self, data: dict):
        """更新概览指标"""
        try:
            # 计算总体指标
            # 迭代71: 缺失=None未知,不以0.00亿冒充实测零流入
            total_net_inflow = None
            north_net_inflow = None
            main_force_inflow = None

            # 从行业数据计算总净流入
            if 'industry_flow' in data and not data['industry_flow'].empty:
                industry_df = data['industry_flow']
                if 'net_inflow' in industry_df.columns:
                    _v = industry_df['net_inflow'].sum(); total_net_inflow = float(_v) if _v == _v else None
                elif '今日主力净流入-净额' in industry_df.columns:
                    _v = industry_df['今日主力净流入-净额'].sum(); total_net_inflow = float(_v) if _v == _v else None
                elif '主力净流入-净额' in industry_df.columns:
                    _v = industry_df['主力净流入-净额'].sum(); total_net_inflow = float(_v) if _v == _v else None

            # 从北向资金数据计算
            if 'north_flow' in data and not data['north_flow'].empty:
                north_df = data['north_flow']
                if 'net_inflow' in north_df.columns:
                    _v = north_df['net_inflow'].iloc[-1] if len(north_df) > 0 else None; north_net_inflow = float(_v) if _v is not None and _v == _v else None
                elif '净流入' in north_df.columns:
                    _v = north_df['净流入'].iloc[-1] if len(north_df) > 0 else None; north_net_inflow = float(_v) if _v is not None and _v == _v else None

            # 从概念数据计算主力资金
            if 'concept_flow' in data and not data['concept_flow'].empty:
                concept_df = data['concept_flow']
                if 'net_inflow' in concept_df.columns:
                    _v = concept_df['net_inflow'].sum(); main_force_inflow = float(_v) if _v == _v else None

            # 更新标签显示
            if hasattr(self, 'net_inflow_label'):
                self.net_inflow_label.setText(f"净流入: {total_net_inflow:.2f}亿" if total_net_inflow is not None else "净流入: --/无数据")
                self.net_inflow_label.setStyleSheet(f"""
                    font-size: 14px; padding: 8px; border-radius: 4px;
                    background-color: {'#eeeeee' if total_net_inflow is None else '#e8f5e8' if total_net_inflow >= 0 else '#ffebee'};
                    color: {'#616161' if total_net_inflow is None else '#2e7d32' if total_net_inflow >= 0 else '#c62828'};
                """)

            if hasattr(self, 'north_flow_label'):
                self.north_flow_label.setText(f"北向资金: {north_net_inflow:.2f}亿" if north_net_inflow is not None else "北向资金: --/无数据")
                self.north_flow_label.setStyleSheet(f"""
                    font-size: 14px; padding: 8px; border-radius: 4px;
                    background-color: {'#eeeeee' if north_net_inflow is None else '#e3f2fd' if north_net_inflow >= 0 else '#fce4ec'};
                    color: {'#616161' if north_net_inflow is None else '#1565c0' if north_net_inflow >= 0 else '#ad1457'};
                """)

            if hasattr(self, 'main_force_label'):
                self.main_force_label.setText(f"主力资金: {main_force_inflow:.2f}亿" if main_force_inflow is not None else "主力资金: --/无数据")
                self.main_force_label.setStyleSheet(f"""
                    font-size: 14px; padding: 8px; border-radius: 4px;
                    background-color: {'#eeeeee' if main_force_inflow is None else '#f3e5f5' if main_force_inflow >= 0 else '#fce4ec'};
                    color: {'#616161' if main_force_inflow is None else '#7b1fa2' if main_force_inflow >= 0 else '#c62828'};
                """)

        except Exception as e:
            logger.error(f" 更新概览指标失败: {e}")

    def _update_data_displays(self, data: dict):
        """更新数据显示"""
        try:
            # 更新行业资金流显示
            if 'industry_flow' in data and not data['industry_flow'].empty:
                industry_df = data['industry_flow']
                industry_text = "行业资金流排行:\n\n"

                # 处理不同的列名格式
                name_col = None
                net_inflow_col = None

                for col in industry_df.columns:
                    if '板块' in col or 'name' in col or '行业' in col:
                        name_col = col
                    elif '净流入' in col or 'net_inflow' in col:
                        net_inflow_col = col

                if name_col and net_inflow_col:
                    # 按净流入排序
                    sorted_df = industry_df.sort_values(net_inflow_col, ascending=False)
                    for _, row in sorted_df.head(10).iterrows():
                        name = row.get(name_col, '未知')
                        net_inflow = row.get(net_inflow_col, 0)
                        industry_text += f"{name}: {net_inflow:+.2f}亿\n"
                else:
                    industry_text += "数据格式不匹配，无法显示详细信息\n"
                    industry_text += f"可用列: {', '.join(industry_df.columns)}\n"

                if hasattr(self, 'industry_text'):
                    self.industry_text.setPlainText(industry_text)

            # 更新概念资金流显示
            if 'concept_flow' in data and not data['concept_flow'].empty:
                concept_df = data['concept_flow']
                concept_text = "概念资金流排行:\n\n"

                # 处理不同的列名格式
                name_col = None
                net_inflow_col = None

                for col in concept_df.columns:
                    if '概念' in col or 'name' in col:
                        name_col = col
                    elif '净流入' in col or 'net_inflow' in col:
                        net_inflow_col = col

                if name_col and net_inflow_col:
                    sorted_df = concept_df.sort_values(net_inflow_col, ascending=False)
                    for _, row in sorted_df.head(10).iterrows():
                        name = row.get(name_col, '未知')
                        net_inflow = row.get(net_inflow_col, 0)
                        concept_text += f"{name}: {net_inflow:+.2f}亿\n"
                else:
                    concept_text += "数据格式不匹配，无法显示详细信息\n"
                    concept_text += f"可用列: {', '.join(concept_df.columns)}\n"

                if hasattr(self, 'concept_text'):
                    self.concept_text.setPlainText(concept_text)

            # 更新北向资金显示
            if 'north_flow' in data and not data['north_flow'].empty:
                north_df = data['north_flow']
                north_text = "北向资金流向:\n\n"

                # 处理不同的列名格式
                date_col = None
                net_inflow_col = None

                for col in north_df.columns:
                    if 'date' in col.lower() or '日期' in col:
                        date_col = col
                    elif '净流入' in col or 'net_inflow' in col:
                        net_inflow_col = col

                if net_inflow_col:
                    for _, row in north_df.tail(5).iterrows():
                        if date_col:
                            date = row.get(date_col, datetime.now())
                            if isinstance(date, str):
                                date_str = date
                            else:
                                date_str = date.strftime('%Y-%m-%d') if hasattr(date, 'strftime') else str(date)
                        else:
                            date_str = datetime.now().strftime('%Y-%m-%d')

                        net_inflow = row.get(net_inflow_col, 0)
                        north_text += f"{date_str}: 净流入 {net_inflow:+.2f}亿\n"
                else:
                    north_text += "数据格式不匹配，无法显示详细信息\n"
                    north_text += f"可用列: {', '.join(north_df.columns)}\n"

                if hasattr(self, 'main_force_text'):
                    self.main_force_text.setPlainText(north_text)

        except Exception as e:
            logger.error(f" 更新数据显示失败: {e}")

    def create_control_buttons(self, layout):
        """创建控制按钮 - 使用基类统一方法"""
        # 使用基类的统一控制按钮布局创建方法
        control_layout = self.create_control_buttons_layout(
            include_export=True,
            include_alert=True,
            custom_buttons=None
        )
        layout.addLayout(control_layout)

    def create_overview_cards(self, layout):
        """创建资金流向概览卡片 - 使用基类统一方法"""
        # 定义概览指标数据
        indicators_data = [
            ("今日净流入", "+28.5亿", "#4CAF50", "↑"),
            ("北向资金", "-12.3亿", "#F44336", "↓"),
            ("融资余额", "9856.7亿", "#2196F3", "→"),
            ("融券余额", "123.4亿", "#4CAF50", "↑"),
            ("大单成交额", "456.7亿", "#4CAF50", "↑"),
            ("成交活跃度", "85%", "#4CAF50", "↑")
        ]

        # 使用基类的统一卡片布局创建方法
        cards_layout = self.create_cards_layout(indicators_data, columns=3)
        layout.addLayout(cards_layout)

    def create_north_flow_chart(self, layout):
        """创建北向资金流向图表"""
        group = QFrame()
        group.setFrameStyle(QFrame.Box | QFrame.Raised)
        group.setStyleSheet("""
            QFrame {
                background-color: white;
                border-radius: 10px;
                padding: 10px;
            }
        """)
        group_layout = QVBoxLayout(group)

        title = QLabel("北向资金流向")
        title.setStyleSheet("font-size: 14px; font-weight: bold;")
        group_layout.addWidget(title)

        self.north_chart = QChart()
        self.north_chart.setTitle("北向资金流向趋势")
        self.north_chart.setAnimationOptions(QChart.SeriesAnimations)

        self.north_chart_view = QChartView(self.north_chart)
        self.north_chart_view.setRenderHint(QPainter.Antialiasing)
        group_layout.addWidget(self.north_chart_view)

        if layout is not None:
            layout.addWidget(group)

    def create_industry_flow_section(self, layout):
        """创建行业资金流向区域"""
        group = QFrame()
        group.setFrameStyle(QFrame.Box | QFrame.Raised)
        group.setStyleSheet("""
            QFrame {
                background-color: white;
                border-radius: 10px;
                padding: 10px;
            }
        """)
        group_layout = QVBoxLayout(group)

        # 标题
        title = QLabel("行业资金流向")
        title.setStyleSheet("font-size: 14px; font-weight: bold;")
        group_layout.addWidget(title)

        # 创建表格和图表的水平布局
        content_layout = QHBoxLayout()

        # 表格部分
        self.industry_table = QTableWidget()
        self.industry_table.setColumnCount(5)
        self.industry_table.setRowCount(10)
        self.industry_table.setHorizontalHeaderLabels(
            ["行业", "净流入(亿)", "流入(亿)", "流出(亿)", "强度"])
        self.industry_table.setStyleSheet("""
            QTableWidget {
                background-color: #f5f5f5;
                alternate-background-color: #e9e9e9;
            }
            QHeaderView::section {
                background-color: #2196F3;
                color: white;
                padding: 6px;
                border: none;
                font-weight: bold;
            }
        """)
        content_layout.addWidget(self.industry_table)

        # 图表部分
        self.industry_figure = Figure(figsize=(6, 4))
        self.industry_canvas = FigureCanvas(self.industry_figure)
        content_layout.addWidget(self.industry_canvas)

        group_layout.addLayout(content_layout)
        if layout is not None:
            layout.addWidget(group)

    def create_concept_flow_section(self, layout):
        """创建概念资金流向区域"""
        group = QFrame()
        group.setFrameStyle(QFrame.Box | QFrame.Raised)
        group.setStyleSheet("""
            QFrame {
                background-color: white;
                border-radius: 10px;
                padding: 10px;
            }
        """)
        group_layout = QVBoxLayout(group)

        # 标题
        title = QLabel("概念资金流向")
        title.setStyleSheet("font-size: 14px; font-weight: bold;")
        group_layout.addWidget(title)

        # 创建表格和图表的水平布局
        content_layout = QHBoxLayout()

        # 表格部分
        self.concept_table = QTableWidget()
        self.concept_table.setColumnCount(5)
        self.concept_table.setRowCount(10)
        self.concept_table.setHorizontalHeaderLabels(
            ["概念", "净流入(亿)", "流入(亿)", "流出(亿)", "强度"])
        self.concept_table.setStyleSheet("""
            QTableWidget {
                background-color: #f5f5f5;
                alternate-background-color: #e9e9e9;
            }
            QHeaderView::section {
                background-color: #2196F3;
                color: white;
                padding: 6px;
                border: none;
                font-weight: bold;
            }
        """)
        content_layout.addWidget(self.concept_table)

        # 图表部分
        self.concept_figure = Figure(figsize=(6, 4))
        self.concept_canvas = FigureCanvas(self.concept_figure)
        content_layout.addWidget(self.concept_canvas)

        group_layout.addLayout(content_layout)
        if layout is not None:
            layout.addWidget(group)

    def create_main_force_analysis(self, layout):
        """创建主力资金分析区域"""
        group = QFrame()
        group.setFrameStyle(QFrame.Box | QFrame.Raised)
        group.setStyleSheet("""
            QFrame {
                background-color: white;
                border-radius: 10px;
                padding: 10px;
            }
        """)
        group_layout = QVBoxLayout(group)

        # 标题
        title = QLabel("主力资金分析")
        title.setStyleSheet("font-size: 14px; font-weight: bold;")
        group_layout.addWidget(title)

        # 创建主力资金分析图表
        self.main_force_figure = Figure(figsize=(10, 4))
        self.main_force_canvas = FigureCanvas(self.main_force_figure)
        group_layout.addWidget(self.main_force_canvas)

        layout.addWidget(group)

    def _get_cached_data(self, key, max_age=300):
        """获取缓存数据"""
        if key in self._data_cache:
            if time.time() - self._cache_time[key] < max_age:
                return self._data_cache[key]
        return None

    def add_custom_indicator(self, name, calculator):
        """添加自定义指标"""
        self._custom_indicators[name] = calculator
        self._refresh_indicators()

    def set_alert(self, indicator, threshold, callback):
        """设置指标预警"""
        self._alerts[indicator] = {
            'threshold': threshold,
            'callback': callback
        }

    def _run_analysis_async(self, button, analysis_func, *args, **kwargs):
        original_text = button.text()
        button.setText("取消")
        button._interrupted = False

        def on_cancel():
            button._interrupted = True
            button.setText(original_text)
            button.setEnabled(True)
            # 重新绑定分析逻辑
            try:
                button.clicked.disconnect()
            except Exception:
                pass
            button.clicked.connect(lambda: self._run_analysis_async(
                button, analysis_func, *args, **kwargs))

        try:
            button.clicked.disconnect()
        except Exception:
            pass
        button.clicked.connect(on_cancel)

        def task():
            try:
                if not getattr(button, '_interrupted', False):
                    result = analysis_func(*args, **kwargs)
                    return result
            except Exception as e:
                if True:  # 使用Loguru日志
                    logger.error(f"分析异常: {str(e)}")
                return None
            finally:
                pass  # completion polled on main thread below (worker has no Qt loop)

        def on_done(future):
            button.setText(original_text)
            button.setEnabled(True)
            # 重新绑定分析逻辑
            try:
                button.clicked.disconnect()
            except Exception:
                pass
            button.clicked.connect(lambda: self._run_analysis_async(
                button, analysis_func, *args, **kwargs))
        if not hasattr(self, '_thread_pool'):
            self._thread_pool = ThreadPoolExecutor(os.cpu_count() * 2)
        future = self._thread_pool.submit(task)
        _poll = QTimer(self); _poll.setInterval(100)
        def _check():
            if future.done(): _poll.stop(); on_done(future)
        _poll.timeout.connect(_check); _poll.start()

    def analyze_fund_flow(self):
        self.refresh_data_async() if hasattr(self,'refresh_data_async') else None

    def export_data(self):
        if hasattr(self,'export_data_async'): self.export_data_async()

    def run_backtest(self):
        logger.warning('资金流回测未接入')

    def _update_overview_cards(self, data):
        """更新概览卡片数据

        Args:
            data: 资金流向数据
        """
        try:
            # 获取概览数据
            overview_data = data.get('overview', {})

            # 更新卡片数据
            cards = self.findChildren(QFrame)
            for card in cards:
                name_label = card.findChild(QLabel)
                if name_label:
                    name = name_label.text()
                    if name in overview_data:
                        value_data = overview_data[name]
                        value_label = card.findChild(
                            QLabel, "", Qt.FindChildrenRecursively)
                        if value_label and value_label != name_label:
                            value_label.setText(str(value_data['value']))
                            trend_label = value_label.parent().findChild(
                                QLabel, "", Qt.FindChildrenRecursively)
                            if trend_label and trend_label != value_label:
                                trend_label.setText(value_data['trend'])
                                trend_label.setStyleSheet(
                                    f"color: {value_data['color']};")
                                value_label.setStyleSheet(
                                    f"color: {value_data['color']};")

        except Exception as e:
            logger.error(f"更新概览卡片失败: {str(e)}")

    def update_fund_flow_data(self, data: dict):
        """更新资金流向数据

        Args:
            data: 资金流向数据字典
        """
        try:
            # 使用QTimer.singleShot确保在主线程中更新UI
            QTimer.singleShot(0, self, lambda: self._update_ui_safely(data))

        except Exception as e:
            logger.error(f"更新资金流向数据失败: {e}")

    def _update_ui_safely(self, data: dict):
        """在主线程中安全地更新UI

        Args:
            data: 资金流向数据字典
        """
        try:
            # 更新数据缓存
            self._data_cache.update(data)
            for _k in data:
                self._cache_time[_k] = time.time()

            # 更新各个指标
            self._update_flow_indicators(data)
            self._update_flow_charts(data)
            self._update_flow_tables(data)

            # 检查预警条件
            self._check_flow_alerts(data)

        except Exception as e:
            logger.error(f"更新UI失败: {e}")

    def _update_north_flow(self, data):
        """异步更新北向资金流向图表"""
        try:
            # 使用QTimer.singleShot确保在主线程中执行UI更新
            QTimer.singleShot(0, self, lambda: self._update_north_flow_ui(data))
        except Exception as e:
            logger.error(f"更新北向资金流向图表失败: {str(e)}")

    def _update_north_flow_ui(self, data):
        """在主线程中更新北向资金流向图表UI"""
        try:
            self.north_chart.removeAllSeries()

            # 创建流入流出柱状图
            bar_set_in = QBarSet("流入")
            bar_set_out = QBarSet("流出")

            # 添加数据
            north_flow_data = data.get('north_flow', {})
            if isinstance(north_flow_data, dict):
                for date, values in north_flow_data.items():
                    if isinstance(values, dict):
                        bar_set_in.append(values.get('inflow', 0))
                        bar_set_out.append(values.get('outflow', 0))

            series = QBarSeries()
            series.append(bar_set_in)
            series.append(bar_set_out)

            self.north_chart.addSeries(series)
            self.north_chart.createDefaultAxes()

        except Exception as e:
            logger.error(f"北向资金流向图表UI更新失败: {str(e)}")

    def _check_alerts(self, data):
        """检查预警条件"""
        for indicator, alert in self._alerts.items():
            value = data.get(indicator, 0)
            if value >= alert['threshold']:
                alert['callback'](indicator, value)

    def update_industry_flow(self):
        """异步更新行业资金流向"""
        try:
            with QMutexLocker(self._update_mutex):
                # 停止现有的计算工作线程
                if self._calculation_worker and self._calculation_worker.isRunning():
                    self._calculation_worker.quit()
                    self._calculation_worker.wait()

                # 创建新的计算工作线程
                self._calculation_worker = FlowDataCalculationWorker("industry_flow", {})
                self._calculation_worker.industry_flow_calculated.connect(self._on_industry_flow_calculated)
                self._calculation_worker.calculation_error.connect(self._on_calculation_error)
                self._calculation_worker.calculation_progress.connect(self._on_calculation_progress)

                # 启动异步计算
                self._calculation_worker.start()

                # 显示加载状态
                self._show_loading_status("正在更新行业资金流向...")

        except Exception as e:
            logger.error(f"启动行业资金流向更新失败: {str(e)}")

    def _on_industry_flow_calculated(self, result: dict):
        """处理行业资金流计算结果"""
        try:
            table_data = result['table_data']

            # 更新表格数据
            self._update_industry_table(table_data)

            # 异步渲染图表
            if self._rendering_worker and self._rendering_worker.isRunning():
                self._rendering_worker.quit()
                self._rendering_worker.wait()

            self._rendering_worker = ChartRenderingWorker("industry_chart", result, self.industry_figure)
            self._rendering_worker.chart_rendered.connect(self._on_industry_chart_rendered)
            self._rendering_worker.rendering_error.connect(self._on_rendering_error)
            self._rendering_worker.start()

        except Exception as e:
            logger.error(f"处理行业资金流计算结果失败: {str(e)}")

    def _update_industry_table(self, table_data: dict):
        """更新行业资金流表格（在主线程中执行）"""
        try:
            industries = table_data['industries']
            inflows = table_data['inflows']
            outflows = table_data['outflows']
            net_flows = table_data['net_flows']
            strengths = table_data['strengths']
            sorted_indices = table_data['sorted_indices']

            # 更新表格
            for i, idx in enumerate(sorted_indices):
                items = [
                    QTableWidgetItem(industries[idx]),
                    QTableWidgetItem(f"{net_flows[idx]:.3f}"),
                    QTableWidgetItem(f"{inflows[idx]:.3f}"),
                    QTableWidgetItem(f"{outflows[idx]:.3f}"),
                    QTableWidgetItem(f"{strengths[idx]:.1f}%")
                ]
                for j, item in enumerate(items):
                    if j > 0:
                        item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                    if j == 1:
                        item.setForeground(
                            QColor("#4CAF50" if net_flows[idx] >= 0 else "#F44336"))
                    self.industry_table.setItem(i, j, item)

            # 添加合计、均值行
            row_count = len(industries)
            self.industry_table.setRowCount(row_count + 2)

            # 合计行
            sum_items = [QTableWidgetItem("合计"),
                         QTableWidgetItem(f"{net_flows.sum():.3f}"),
                         QTableWidgetItem(f"{inflows.sum():.3f}"),
                         QTableWidgetItem(f"{outflows.sum():.3f}"),
                         QTableWidgetItem("")]
            for j, item in enumerate(sum_items):
                item.setBackground(QColor("#e3f2fd"))
                item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                self.industry_table.setItem(row_count, j, item)

            # 均值行
            mean_items = [QTableWidgetItem("均值"),
                          QTableWidgetItem(f"{net_flows.mean():.3f}"),
                          QTableWidgetItem(f"{inflows.mean():.3f}"),
                          QTableWidgetItem(f"{outflows.mean():.3f}"),
                          QTableWidgetItem(f"{strengths.mean():.1f}%")]
            for j, item in enumerate(mean_items):
                item.setBackground(QColor("#fffde7"))
                item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                self.industry_table.setItem(row_count + 1, j, item)

            # 极值高亮
            max_net_idx = np.argmax(net_flows)
            min_net_idx = np.argmin(net_flows)
            max_str_idx = np.argmax(strengths)
            min_str_idx = np.argmin(strengths)
            self.industry_table.item(max_net_idx, 1).setBackground(QColor("#ffe082"))
            self.industry_table.item(min_net_idx, 1).setBackground(QColor("#ffccbc"))
            self.industry_table.item(max_str_idx, 4).setBackground(QColor("#b2ff59"))
            self.industry_table.item(min_str_idx, 4).setBackground(QColor("#ffcdd2"))

        except Exception as e:
            logger.error(f"更新行业资金流表格失败: {str(e)}")

    def _on_industry_chart_rendered(self, chart_type: str, result):
        """处理行业图表渲染完成"""
        try:
            self.industry_canvas.draw()
            self._hide_loading_status()
            logger.info("行业资金流向更新完成")
        except Exception as e:
            logger.error(f"行业图表渲染完成处理失败: {str(e)}")

    def update_concept_flow(self):
        """异步更新概念资金流向"""
        try:
            with QMutexLocker(self._update_mutex):
                # 停止现有的计算工作线程
                if self._calculation_worker and self._calculation_worker.isRunning():
                    self._calculation_worker.quit()
                    self._calculation_worker.wait()

                # 创建新的计算工作线程
                self._calculation_worker = FlowDataCalculationWorker("concept_flow", {})
                self._calculation_worker.concept_flow_calculated.connect(self._on_concept_flow_calculated)
                self._calculation_worker.calculation_error.connect(self._on_calculation_error)
                self._calculation_worker.calculation_progress.connect(self._on_calculation_progress)

                # 启动异步计算
                self._calculation_worker.start()

                # 显示加载状态
                self._show_loading_status("正在更新概念资金流向...")

        except Exception as e:
            logger.error(f"启动概念资金流向更新失败: {str(e)}")

    def _on_concept_flow_calculated(self, result: dict):
        """处理概念资金流计算结果"""
        try:
            table_data = result['table_data']

            # 更新表格数据
            self._update_concept_table(table_data)

            # 异步渲染图表
            if self._rendering_worker and self._rendering_worker.isRunning():
                self._rendering_worker.quit()
                self._rendering_worker.wait()

            self._rendering_worker = ChartRenderingWorker("concept_chart", result, self.concept_figure)
            self._rendering_worker.chart_rendered.connect(self._on_concept_chart_rendered)
            self._rendering_worker.rendering_error.connect(self._on_rendering_error)
            self._rendering_worker.start()

        except Exception as e:
            logger.error(f"处理概念资金流计算结果失败: {str(e)}")

    def _update_concept_table(self, table_data: dict):
        """更新概念资金流表格（在主线程中执行）"""
        try:
            concepts = table_data['concepts']
            inflows = table_data['inflows']
            outflows = table_data['outflows']
            net_flows = table_data['net_flows']
            strengths = table_data['strengths']
            sorted_indices = table_data['sorted_indices']

            # 更新表格
            for i, idx in enumerate(sorted_indices):
                items = [
                    QTableWidgetItem(concepts[idx]),
                    QTableWidgetItem(f"{net_flows[idx]:.3f}"),
                    QTableWidgetItem(f"{inflows[idx]:.3f}"),
                    QTableWidgetItem(f"{outflows[idx]:.3f}"),
                    QTableWidgetItem(f"{strengths[idx]:.1f}%")
                ]
                for j, item in enumerate(items):
                    if j > 0:
                        item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                    if j == 1:
                        item.setForeground(
                            QColor("#4CAF50" if net_flows[idx] >= 0 else "#F44336"))
                    self.concept_table.setItem(i, j, item)

            # 添加合计、均值行
            row_count = len(concepts)
            self.concept_table.setRowCount(row_count + 2)

            # 合计行
            sum_items = [QTableWidgetItem("合计"),
                         QTableWidgetItem(f"{net_flows.sum():.3f}"),
                         QTableWidgetItem(f"{inflows.sum():.3f}"),
                         QTableWidgetItem(f"{outflows.sum():.3f}"),
                         QTableWidgetItem("")]
            for j, item in enumerate(sum_items):
                item.setBackground(QColor("#e3f2fd"))
                item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                self.concept_table.setItem(row_count, j, item)

            # 均值行
            mean_items = [QTableWidgetItem("均值"),
                          QTableWidgetItem(f"{net_flows.mean():.3f}"),
                          QTableWidgetItem(f"{inflows.mean():.3f}"),
                          QTableWidgetItem(f"{outflows.mean():.3f}"),
                          QTableWidgetItem(f"{strengths.mean():.1f}%")]
            for j, item in enumerate(mean_items):
                item.setBackground(QColor("#fffde7"))
                item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                self.concept_table.setItem(row_count + 1, j, item)

            # 极值高亮
            max_net_idx = np.argmax(net_flows)
            min_net_idx = np.argmin(net_flows)
            max_str_idx = np.argmax(strengths)
            min_str_idx = np.argmin(strengths)
            self.concept_table.item(max_net_idx, 1).setBackground(QColor("#ffe082"))
            self.concept_table.item(min_net_idx, 1).setBackground(QColor("#ffccbc"))
            self.concept_table.item(max_str_idx, 4).setBackground(QColor("#b2ff59"))
            self.concept_table.item(min_str_idx, 4).setBackground(QColor("#ffcdd2"))

        except Exception as e:
            logger.error(f"更新概念资金流表格失败: {str(e)}")

    def _on_concept_chart_rendered(self, chart_type: str, result):
        """处理概念图表渲染完成"""
        try:
            self.concept_canvas.draw()
            self._hide_loading_status()
            logger.info("概念资金流向更新完成")
        except Exception as e:
            logger.error(f"概念图表渲染完成处理失败: {str(e)}")

    def update_main_force_analysis(self):
        """异步更新主力资金分析"""
        try:
            with QMutexLocker(self._update_mutex):
                # 停止现有的计算工作线程
                if self._calculation_worker and self._calculation_worker.isRunning():
                    self._calculation_worker.quit()
                    self._calculation_worker.wait()

                # 创建新的计算工作线程
                self._calculation_worker = FlowDataCalculationWorker("main_force", {})
                self._calculation_worker.main_force_calculated.connect(self._on_main_force_calculated)
                self._calculation_worker.calculation_error.connect(self._on_calculation_error)
                self._calculation_worker.calculation_progress.connect(self._on_calculation_progress)

                # 启动异步计算
                self._calculation_worker.start()

                # 显示加载状态
                self._show_loading_status("正在更新主力资金分析...")

        except Exception as e:
            logger.error(f"启动主力资金分析更新失败: {str(e)}")

    def _on_main_force_calculated(self, result: dict):
        """处理主力资金分析计算结果"""
        try:
            # 异步渲染图表
            if self._rendering_worker and self._rendering_worker.isRunning():
                self._rendering_worker.quit()
                self._rendering_worker.wait()

            self._rendering_worker = ChartRenderingWorker("main_force_chart", result, self.main_force_figure)
            self._rendering_worker.chart_rendered.connect(self._on_main_force_chart_rendered)
            self._rendering_worker.rendering_error.connect(self._on_rendering_error)
            self._rendering_worker.start()

        except Exception as e:
            logger.error(f"处理主力资金分析计算结果失败: {str(e)}")

    def _on_main_force_chart_rendered(self, chart_type: str, result):
        """处理主力资金分析图表渲染完成"""
        try:
            self.main_force_canvas.draw()
            self._hide_loading_status()
            logger.info("主力资金分析更新完成")
        except Exception as e:
            logger.error(f"主力资金分析图表渲染完成处理失败: {str(e)}")

    # 添加辅助方法
    def _show_loading_status(self, message: str):
        """显示加载状态"""
        try:
            # 可以在这里添加加载状态的UI显示
            if True:  # 使用Loguru日志
                logger.info(message)
        except Exception as e:
            logger.error(f"显示加载状态失败: {str(e)}")

    def _hide_loading_status(self):
        """隐藏加载状态"""
        try:
            # 可以在这里隐藏加载状态的UI显示
            pass
        except Exception as e:
            logger.error(f"隐藏加载状态失败: {str(e)}")

    def _on_calculation_error(self, error_message: str):
        """处理计算错误"""
        try:
            self._hide_loading_status()
            if True:  # 使用Loguru日志
                logger.error(f"资金流数据计算错误: {error_message}")
            else:
                logger.error(f"资金流数据计算错误: {error_message}")
        except Exception as e:
            logger.error(f"处理计算错误失败: {str(e)}")

    def _on_rendering_error(self, error_message: str):
        """处理渲染错误"""
        try:
            self._hide_loading_status()
            logger.error(f"图表渲染错误: {error_message}")

        except Exception as e:
            logger.error(f"处理渲染错误失败: {str(e)}")

    def _on_calculation_progress(self, progress: int, message: str):
        """处理计算进度"""
        try:
            # 可以在这里更新进度显示
            logger.debug(f"计算进度 {progress}%: {message}")
        except Exception as e:
            logger.error(f"处理计算进度失败: {str(e)}")

    def closeEvent(self, event):
        """关闭事件处理 - 简化版本"""
        try:
            # 停止定时器
            if hasattr(self, 'update_timer'):
                self.update_timer.stop()

            logger.info("资金流组件已关闭")

        except Exception as e:
            logger.error(f" 关闭资金流组件时出错: {e}")
        finally:
            super().closeEvent(event)

    # 删除复杂的工作线程相关方法，保留基本功能
    def set_kdata(self, kdata):
        """设置K线数据 - 简化版本"""
        try:
            if kdata is not None:
                logger.info("资金流组件接收到K线数据")
                # 触发数据更新
                QTimer.singleShot(500, self.update_data_async)
        except Exception as e:
            logger.error(f" 设置K线数据失败: {e}")

    def refresh_data(self):
        """刷新数据 - 兼容基类接口"""
        self.refresh_data_async()

    def clear_data(self):
        """清除数据 - 兼容基类接口"""
        try:
            self.industry_text.setPlainText("行业资金流数据已清除")
            self.concept_text.setPlainText("概念资金流数据已清除")
            self.main_force_text.setPlainText("主力资金数据已清除")

            self.net_inflow_label.setText("净流入: --")
            self.north_flow_label.setText("北向资金: --")
            self.main_force_label.setText("主力资金: --")

            self.status_label.setText("状态: 数据已清除")

        except Exception as e:
            logger.error(f" 清除数据失败: {e}")

    # 保留必要的基类兼容方法，但简化实现
    def _fetch_fund_flow_data(self) -> dict:
        """获取资金流数据 - 简化版本"""
        return self._get_fund_flow_data_via_tet()
