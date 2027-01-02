from loguru import logger
"""
专业级回测UI系统
提供实时图表、交互式仪表板、多维度数据展示
对标Bloomberg Terminal、Wind、TradingView等专业平台UI标准
"""

try:  # R6: 可选 UI 依赖, 缺失时模块可导入、调用时如实报错
    import streamlit as st
except ImportError:
    st = None
try:
    import plotly.graph_objects as go
    import plotly.express as px
    from plotly.subplots import make_subplots
except ImportError:
    go = px = make_subplots = None
import pandas as pd
import numpy as np
import asyncio
import threading
import queue
import time
from typing import Dict, List, Optional, Any, Tuple, Union
from datetime import datetime, timedelta
from dataclasses import dataclass
import json
import re
from pathlib import Path
import base64
from io import BytesIO
try:
    import matplotlib.pyplot as plt
except ImportError:
    plt = None
try:
    import seaborn as sns
except ImportError:
    sns = None
import psutil
from backtest.real_time_backtest_monitor import RealTimeBacktestMonitor, MonitoringLevel
from backtest.ultra_performance_optimizer import UltraPerformanceOptimizer, PerformanceLevel
from backtest.unified_backtest_engine import UnifiedBacktestEngine, BacktestLevel, UnifiedRiskMetrics



def _result_order_key(key, value, index):
    """最新结果统一排序键:(有时间戳, 时间戳, 序号, 插入序)。

    时间戳来源优先级:value 的 timestamp/created_at/completed_at/
    finished_at(datetime/epoch/ISO串) > key 的 %Y%m%d_%H%M%S_%f
    前缀(_start_backtest 生成)。序号:value 的 sequence/seq/
    run_id 整数。皆无时退插入序(后插入为新)。各渲染点共用,
    不得一处按插入序[-1]、一处按 key 字符串 max 各选一份。"""
    # 时间同义别名分组互核:(timestamp,created_at) 与
    # (completed_at,finished_at) 组内相差>1s=冲突行未评估,不得
    # 取首值冒充最新;created 与 completed 本就是不同事件,跨组
    # 不同不算冲突,取值仍按原优先级。未来时间戳(超5min时钟
    # 容差)同样未评估排最后,不得恒压过真实最新。层级:2=可信
    # 时间戳,1=无戳(退插入序),0=未来/冲突未评估。
    _ts = None
    _unevaluated = False
    if isinstance(value, dict):
        def _parse_one(_v):
            try:
                if isinstance(_v, datetime):
                    _one = _v.timestamp()
                elif isinstance(_v, (int, float)) \
                        and not isinstance(_v, bool):
                    _one = float(_v)
                elif isinstance(_v, str) and _v.strip():
                    _one = datetime.fromisoformat(
                        _v.strip().replace('Z', '+00:00')).timestamp()
                else:
                    return None
            except Exception:
                return None
            return _one if _one == _one and abs(_one) != float('inf') \
                else None

        for _group in (('timestamp', 'created_at'),
                       ('completed_at', 'finished_at')):
            _parsed = [p for p in (_parse_one(value.get(_f))
                                   for _f in _group) if p is not None]
            if not _parsed:
                continue
            if max(_parsed) - min(_parsed) > 1.0 or \
                    max(_parsed) > time.time() + 300:
                _unevaluated = True
                _ts = None
                break
            if _ts is None:
                _ts = max(_parsed)
    if _ts is None and not _unevaluated and isinstance(key, str):
        _m = re.match(r'^(\d{8}_\d{6}_\d{6})', key)
        if _m:
            try:
                _ts = datetime.strptime(
                    _m.group(1), '%Y%m%d_%H%M%S_%f').timestamp()
            except Exception:
                _ts = None
    if _ts is not None and _ts > time.time() + 300:
        _ts = None
        _unevaluated = True
    _seq = -1
    if isinstance(value, dict):
        for _f in ('sequence', 'seq', 'run_id'):
            _v = value.get(_f)
            if isinstance(_v, int) and not isinstance(_v, bool):
                _seq = _v
                break
    _tier = 2 if _ts is not None else (0 if _unevaluated else 1)
    return (_tier, _ts or 0.0, _seq, index)


def _latest_backtest_result(results):
    """按时间戳/序号统一选最新回测结果;空集返回 None。"""
    if not results:
        return None
    if isinstance(results, dict):
        _items = list(results.items())
    else:
        _items = [(None, _v) for _v in results]
    if not _items:
        return None
    return max((_result_order_key(_k, _v, _i), _v)
               for _i, (_k, _v) in enumerate(_items))[1]


def _latest_monitoring_data(monitoring_data):
    """监控数据同口径选最新(时间戳优先,无戳退插入序)。"""
    if not monitoring_data:
        return None
    return max((_result_order_key(None, _v, _i), _v)
               for _i, _v in enumerate(monitoring_data))[1]


class UITheme:
    """UI主题配置"""

    # 专业深色主题（对标Bloomberg）
    PROFESSIONAL_DARK = {
        "background": "#0E1117",
        "secondary_background": "#1E2329",
        "text_primary": "#FFFFFF",
        "text_secondary": "#B0B3B8",
        "accent_blue": "#00D4FF",
        "accent_green": "#00FF88",
        "accent_red": "#FF4B4B",
        "accent_yellow": "#FFD700",
        "accent_purple": "#8B5CF6",
        "border": "#2D3748",
        "success": "#10B981",
        "warning": "#F59E0B",
        "error": "#EF4444",
        "info": "#3B82F6"
    }

    # 专业浅色主题（对标Wind）
    PROFESSIONAL_LIGHT = {
        "background": "#FFFFFF",
        "secondary_background": "#F8F9FA",
        "text_primary": "#1A202C",
        "text_secondary": "#4A5568",
        "accent_blue": "#0066CC",
        "accent_green": "#00AA44",
        "accent_red": "#CC0000",
        "accent_yellow": "#FF8800",
        "accent_purple": "#6B46C1",
        "border": "#E2E8F0",
        "success": "#059669",
        "warning": "#D97706",
        "error": "#DC2626",
        "info": "#2563EB"
    }


class ProfessionalUISystem:
    """
    专业级回测UI系统
    提供Bloomberg Terminal级别的用户体�?
    """

    def __init__(self, theme: str = "dark"):
        """
        初始化专业UI系统

        Args:
            theme: UI主题 ("dark" �?"light")
        """
        self.theme = UITheme.PROFESSIONAL_DARK if theme == "dark" else UITheme.PROFESSIONAL_LIGHT
        self.data_queue = queue.Queue(maxsize=10000)
        self.update_thread = None
        self.is_running = False
        # 纯Loguru架构，移除log_manager依赖

        # 配置Streamlit页面
        self._configure_streamlit()

        # 初始化状�?
        if 'backtest_results' not in st.session_state:
            st.session_state.backtest_results = {}
        if 'monitoring_data' not in st.session_state:
            st.session_state.monitoring_data = []
        if 'selected_metrics' not in st.session_state:
            st.session_state.selected_metrics = [
                'cumulative_return', 'drawdown', 'sharpe_ratio']
        if 'alerts' not in st.session_state:
            st.session_state.alerts = []
        if 'backtest_data' not in st.session_state:
            st.session_state.backtest_data = None
        if 'backtest_engine' not in st.session_state:
            st.session_state.backtest_engine = None
        if 'monitor' not in st.session_state:
            st.session_state.monitor = None

    def _configure_streamlit(self):
        """配置Streamlit页面"""
        st.set_page_config(
            page_title="FactorWeave-Quant Professional Backtest System",
            page_icon="",
            layout="wide",
            initial_sidebar_state="expanded"
        )

        # 自定义CSS样式
        self._inject_custom_css()

    def _inject_custom_css(self):
        """注入自定义CSS样式"""
        css = f"""
        <style>
        /* 主题色彩 */
        .stApp {{
            background-color: {self.theme["background"]};
            color: {self.theme["text_primary"]};
        }}
        
        /* 侧边栏样�?*/
        .css-1d391kg {{
            background-color: {self.theme["secondary_background"]};
        }}
        
        /* 指标卡片样式 */
        .metric-card {{
            background: linear-gradient(135deg, {self.theme["secondary_background"]}, {self.theme["border"]});
            padding: 20px;
            border-radius: 10px;
            border: 1px solid {self.theme["border"]};
            margin: 10px 0;
        }}
        
        /* 成功指标 */
        .metric-success {{
            border-left: 4px solid {self.theme["success"]};
        }}
        
        /* 警告指标 */
        .metric-warning {{
            border-left: 4px solid {self.theme["warning"]};
        }}
        
        /* 错误指标 */
        .metric-error {{
            border-left: 4px solid {self.theme["error"]};
        }}
        
        /* 标题样式 */
        .main-title {{
            color: {self.theme["accent_blue"]};
            font-size: 2.5rem;
            font-weight: bold;
            text-align: center;
            margin-bottom: 30px;
            text-shadow: 2px 2px 4px rgba(0,0,0,0.3);
        }}
        
        /* 子标题样�?*/
        .sub-title {{
            color: {self.theme["accent_green"]};
            font-size: 1.5rem;
            font-weight: 600;
            margin: 20px 0 10px 0;
            border-bottom: 2px solid {self.theme["accent_green"]};
            padding-bottom: 5px;
        }}
        
        /* 状态指示器 */
        .status-indicator {{
            display: inline-block;
            width: 12px;
            height: 12px;
            border-radius: 50%;
            margin-right: 8px;
        }}
        
        .status-running {{
            background-color: {self.theme["success"]};
            animation: pulse 2s infinite;
        }}
        
        .status-stopped {{
            background-color: {self.theme["error"]};
        }}
        
        .status-warning {{
            background-color: {self.theme["warning"]};
        }}
        
        @keyframes pulse {{
            0% {{ opacity: 1; }}
            50% {{ opacity: 0.5; }}
            100% {{ opacity: 1; }}
        }}
        
        /* 按钮样式 */
        .stButton > button {{
            background: linear-gradient(45deg, {self.theme["accent_blue"]}, {self.theme["accent_purple"]});
            color: white;
            border: none;
            border-radius: 8px;
            padding: 10px 20px;
            font-weight: 600;
            transition: all 0.3s ease;
        }}
        
        .stButton > button:hover {{
            transform: translateY(-2px);
            background-color: #f0f0f0;
        }}
        
        /* 选择框样�?*/
        .stSelectbox > div > div {{
            background-color: {self.theme["secondary_background"]};
            border: 1px solid {self.theme["border"]};
        }}
        
        /* 数据表格样式 */
        .dataframe {{
            background-color: {self.theme["secondary_background"]};
            border: 1px solid {self.theme["border"]};
        }}
        
        /* 图表容器 */
        .chart-container {{
            background-color: {self.theme["secondary_background"]};
            border-radius: 10px;
            padding: 15px;
            margin: 10px 0;
            border: 1px solid {self.theme["border"]};
        }}
        
        /* 实时数据�?*/
        .real-time-data {{
            background: linear-gradient(90deg, {self.theme["accent_blue"]}22, {self.theme["accent_green"]}22);
            border-radius: 8px;
            padding: 15px;
            margin: 10px 0;
            border-left: 4px solid {self.theme["accent_blue"]};
        }}
        
        /* 预警消息 */
        .alert-critical {{
            background-color: {self.theme["error"]}22;
            border: 1px solid {self.theme["error"]};
            border-radius: 8px;
            padding: 15px;
            margin: 10px 0;
        }}
        
        .alert-warning {{
            background-color: {self.theme["warning"]}22;
            border: 1px solid {self.theme["warning"]};
            border-radius: 8px;
            padding: 15px;
            margin: 10px 0;
        }}
        
        .alert-info {{
            background-color: {self.theme["info"]}22;
            border: 1px solid {self.theme["info"]};
            border-radius: 8px;
            padding: 15px;
            margin: 10px 0;
        }}
        
        /* 滚动条样�?*/
        ::-webkit-scrollbar {{
            width: 8px;
        }}
        
        ::-webkit-scrollbar-track {{
            background: {self.theme["secondary_background"]};
        }}
        
        ::-webkit-scrollbar-thumb {{
            background: {self.theme["accent_blue"]};
            border-radius: 4px;
        }}
        
        ::-webkit-scrollbar-thumb:hover {{
            background: {self.theme["accent_purple"]};
        }}
        </style>
        """
        st.markdown(css, unsafe_allow_html=True)

    def render_main_dashboard(self):
        """渲染主仪表板"""
        # 主标�?
        st.markdown(
            '<h1 class="main-title"> FactorWeave-Quant Professional Backtest System</h1>', unsafe_allow_html=True)

        # 顶部状态栏
        self._render_status_bar()

        # 主要内容区域
        col1, col2, col3 = st.columns([2, 3, 2])

        with col1:
            self._render_control_panel()
            self._render_metrics_summary()

        with col2:
            self._render_main_charts()

        with col3:
            self._render_real_time_monitor()
            self._render_alerts_panel()

    def _render_status_bar(self):
        """渲染状态栏"""
        col1, col2, col3, col4, col5 = st.columns(5)

        with col1:
            status = "运行中" if self.is_running else "已停止"
            status_class = "status-running" if self.is_running else "status-stopped"
            st.markdown(
                f'<div class="real-time-data"><span class="status-indicator {status_class}"></span>系统状态: {status}</div>',
                unsafe_allow_html=True
            )

        with col2:
            current_time = datetime.now().strftime("%H:%M:%S")
            st.markdown(
                f'<div class="real-time-data">⏰ 当前时间: {current_time}</div>', unsafe_allow_html=True)

        with col3:
            if st.session_state.backtest_results:
                latest_result = _latest_backtest_result(
                    st.session_state.backtest_results)
                risk_metrics = latest_result.get('risk_metrics', {})
                sharpe = getattr(risk_metrics, 'sharpe_ratio', None) if hasattr(
                    risk_metrics, 'sharpe_ratio') else risk_metrics.get('sharpe_ratio')
                _sh = f"{sharpe:.3f}" if isinstance(sharpe,(int,float)) and not isinstance(sharpe,bool) and sharpe==sharpe else "--"
                st.markdown(
                    f'<div class="real-time-data"> Sharpe比率: {_sh}</div>', unsafe_allow_html=True)

        with col4:
            if st.session_state.monitoring_data:
                latest_data = _latest_monitoring_data(st.session_state.monitoring_data)
                _cr = latest_data.get('cumulative_return'); return_rate = _cr * 100 if isinstance(_cr,(int,float)) and _cr==_cr else None
                color = self.theme["success"] if (return_rate or 0) >= 0 else self.theme["error"]
                _rr = f"{return_rate:.2f}%" if return_rate is not None else "--"
                st.markdown(
                    f'<div class="real-time-data"> 累积收益: <span style="color:{color}">{_rr}</span></div>',
                    unsafe_allow_html=True
                )

        with col5:
            if st.session_state.monitoring_data:
                latest_data = _latest_monitoring_data(st.session_state.monitoring_data)
                _dd = latest_data.get('max_drawdown'); drawdown = _dd * 100 if isinstance(_dd,(int,float)) and _dd==_dd else None
                st.markdown(
                    f'<div class="real-time-data"> 最大回撤: {drawdown:.2f}%</div>' if drawdown is not None else '<div class="real-time-data"> 最大回撤: --</div>', unsafe_allow_html=True)

    def _render_control_panel(self):
        """渲染控制面板"""
        st.markdown('<h3 class="sub-title">�?控制面板</h3>',
                    unsafe_allow_html=True)

        with st.container():
            # 回测参数设置
            st.subheader("回测参数")

            initial_capital = st.number_input(
                "初始资金", min_value=10000, max_value=10000000, value=1000000, step=10000)
            position_size = st.slider(
                "仓位大小", min_value=0.1, max_value=1.0, value=0.95, step=0.05)
            commission_pct = st.number_input(
                "手续费率", min_value=0.0001, max_value=0.01, value=0.0003, step=0.0001, format="%.4f")

            # 专业级别选择
            professional_level = st.selectbox(
                "专业级别",
                options=["RETAIL", "INSTITUTIONAL",
                         "HEDGE_FUND", "INVESTMENT_BANK"],
                index=3,
                help="选择回测的专业级别，影响计算精度和指标数量"
            )

            # 性能级别选择
            performance_level = st.selectbox(
                "性能级别",
                options=["STANDARD", "HIGH", "ULTRA", "EXTREME"],
                index=2,
                help="选择性能优化级别，影响计算速度"
            )

            # 监控级别选择
            monitoring_level = st.selectbox(
                "监控级别",
                options=["BASIC", "STANDARD", "ADVANCED", "REAL_TIME"],
                index=3,
                help="选择实时监控级别"
            )

            # 控制按钮
            col1, col2 = st.columns(2)
            with col1:
                if st.button("开始回测", use_container_width=True):
                    st.session_state['_monitoring_level'] = monitoring_level
                    self._start_backtest(
                        initial_capital, position_size, commission_pct, professional_level, performance_level)

            with col2:
                if st.button("停止监控", use_container_width=True):
                    self._stop_monitoring()

    def _render_metrics_summary(self):
        """渲染指标摘要"""
        st.markdown('<h3 class="sub-title"> 关键指标</h3>',
                    unsafe_allow_html=True)

        if st.session_state.backtest_results:
            latest_result = _latest_backtest_result(
                st.session_state.backtest_results)
            risk_metrics = latest_result.get('risk_metrics', {})

            # 处理风险指标（可能是对象或字典）
            if hasattr(risk_metrics, '__dict__'):
                # 如果是对象，转换为字�?
                metrics_dict = risk_metrics.__dict__
            else:
                # 如果已经是字�?
                metrics_dict = risk_metrics

            import math as _m
            def _fmt(v, spec):
                return format(v, spec) if isinstance(v,(int,float)) and not isinstance(v,bool) and _m.isfinite(v) else '--'
            total_return = metrics_dict.get('total_return')
            annualized_return = metrics_dict.get('annualized_return')
            metric_class = "metric-success" if isinstance(total_return,(int,float)) and _m.isfinite(total_return) and total_return >= 0 else "metric-error"
            st.markdown(f'''
            <div class="metric-card {metric_class}">
                <h4> 总收益率</h4>
                <h2>{_fmt(total_return, ".2%")}</h2>
                <p>年化收益: {_fmt(annualized_return, ".2%")}</p>
            </div>
            ''', unsafe_allow_html=True)
            sharpe_ratio = metrics_dict.get('sharpe_ratio')
            max_drawdown = metrics_dict.get('max_drawdown')
            metric_class = "metric-success" if isinstance(sharpe_ratio,(int,float)) and _m.isfinite(sharpe_ratio) and sharpe_ratio >= 1.0 else "metric-warning" if isinstance(sharpe_ratio,(int,float)) and _m.isfinite(sharpe_ratio) and sharpe_ratio >= 0.5 else "metric-error"
            st.markdown(f'''
            <div class="metric-card {metric_class}">
                <h4> Sharpe比率</h4>
                <h2>{_fmt(sharpe_ratio, ".3f")}</h2>
                <p>最大回撤: {_fmt(max_drawdown, ".2%")}</p>
            </div>
            ''', unsafe_allow_html=True)
            win_rate = metrics_dict.get('win_rate')
            profit_factor = metrics_dict.get('profit_factor')
            metric_class = "metric-success" if isinstance(win_rate,(int,float)) and _m.isfinite(win_rate) and win_rate >= 0.5 else "metric-warning" if isinstance(win_rate,(int,float)) and _m.isfinite(win_rate) and win_rate >= 0.4 else "metric-error"
            st.markdown(f'''
            <div class="metric-card {metric_class}">
                <h4> 胜率</h4>
                <h2>{_fmt(win_rate, ".2%")}</h2>
                <p>盈利因子: {_fmt(profit_factor, ".2f")}</p>
            </div>
            ''', unsafe_allow_html=True)

    def _render_main_charts(self):
        """渲染主要图表"""
        st.markdown('<h3 class="sub-title"> 实时图表</h3>',
                    unsafe_allow_html=True)

        # 图表选项
        tab1, tab2, tab3, tab4 = st.tabs(
            [" 收益分析", "风险分析", "交易分析", "性能分析"])

        with tab1:
            self._render_performance_charts()

        with tab2:
            self._render_risk_charts()

        with tab3:
            self._render_trading_charts()

        with tab4:
            self._render_performance_analysis_charts()

    def _render_performance_charts(self):
        """渲染收益分析图表"""
        if not st.session_state.monitoring_data:
            st.info("暂无监控数据，请先开始回测")
            return

        # 准备数据
        df = pd.DataFrame(st.session_state.monitoring_data)
        if df.empty:
            st.warning("监控数据为空")
            return

        # 创建子图
        fig = make_subplots(
            rows=2, cols=2,
            subplot_titles=["累积收益率", "回撤分析", "收益分布", "滚动Sharpe比率"],
            specs=[[{"secondary_y": False}, {"secondary_y": False}],
                   [{"secondary_y": False}, {"secondary_y": False}]]
        )

        # 累积收益率
        if 'cumulative_return' in df.columns:
            fig.add_trace(
                go.Scatter(
                    x=df.index,
                    y=df['cumulative_return'] * 100,
                    name="累积收益率",
                    line=dict(color=self.theme["accent_green"], width=2)
                ),
                row=1, col=1
            )

        # 回撤分析
        if 'current_drawdown' in df.columns:
            fig.add_trace(
                go.Scatter(
                    x=df.index,
                    y=df['current_drawdown'] * 100,
                    name="回撤分析",
                    fill='tonexty',
                    line=dict(color=self.theme["accent_red"], width=1)
                ),
                row=1, col=2
            )

        # 收益分布
        if 'current_return' in df.columns:
            fig.add_trace(
                go.Histogram(
                    x=df['current_return'] * 100,
                    name="收益分布",
                    marker_color=self.theme["accent_blue"],
                    opacity=0.7
                ),
                row=2, col=1
            )

        # 滚动Sharpe比率
        if 'sharpe_ratio' in df.columns and len(df) > 20:
            rolling_sharpe = df['sharpe_ratio'].rolling(window=20).mean()
            fig.add_trace(
                go.Scatter(
                    x=df.index,
                    y=rolling_sharpe,
                    name="滚动Sharpe",
                    line=dict(color=self.theme["accent_purple"], width=2)
                ),
                row=2, col=2
            )

        # 更新布局
        fig.update_layout(
            height=600,
            showlegend=True,
            title_text="收益分析仪表板",
            plot_bgcolor=self.theme["background"],
            paper_bgcolor=self.theme["background"],
            font_color=self.theme["text_primary"]
        )

        st.plotly_chart(fig, use_container_width=True)

    def _render_risk_charts(self):
        """渲染风险分析图表"""
        if not st.session_state.monitoring_data:
            st.info("暂无监控数据，请先开始回测")
            return

        df = pd.DataFrame(st.session_state.monitoring_data)
        if df.empty:
            st.warning("监控数据为空")
            return

        # 创建风险分析图表
        fig = make_subplots(
            rows=2, cols=2,
            subplot_titles=["VaR分析", "波动率分析", "风险调整收益", "回撤持续期"],
            specs=[[{"secondary_y": False}, {"secondary_y": False}],
                   [{"secondary_y": False}, {"secondary_y": False}]]
        )

        # VaR分析
        if 'var_95' in df.columns:
            fig.add_trace(
                go.Scatter(
                    x=df.index,
                    y=df['var_95'] * 100,
                    name="VaR分析",
                    line=dict(color=self.theme["accent_red"], width=2)
                ),
                row=1, col=1
            )

        # 波动率分析
        if 'volatility' in df.columns:
            fig.add_trace(
                go.Scatter(
                    x=df.index,
                    y=df['volatility'] * 100,
                    name="波动率分析",
                    line=dict(color=self.theme["accent_yellow"], width=2)
                ),
                row=1, col=2
            )

        # 风险调整收益
        if 'sharpe_ratio' in df.columns:
            fig.add_trace(
                go.Scatter(
                    x=df.index,
                    y=df['sharpe_ratio'],
                    name="风险调整收益",
                    line=dict(color=self.theme["accent_blue"], width=2)
                ),
                row=2, col=1
            )

        # 回撤持续期
        if 'current_drawdown' in df.columns:
            drawdown_duration = self._calculate_drawdown_duration(
                df['current_drawdown'])
            if drawdown_duration is None:
                drawdown_duration = []  # 未评估不画假零持续期
            fig.add_trace(
                go.Bar(
                    x=list(range(len(drawdown_duration))),
                    y=drawdown_duration,
                    name="回撤持续期",
                    marker_color=self.theme["accent_purple"]
                ),
                row=2, col=2
            )

        # 更新布局
        fig.update_layout(
            height=600,
            showlegend=True,
            title_text="风险分析仪表板",
            plot_bgcolor=self.theme["background"],
            paper_bgcolor=self.theme["background"],
            font_color=self.theme["text_primary"]
        )

        st.plotly_chart(fig, use_container_width=True)

    def _calculate_drawdown_duration(self, drawdown_series: pd.Series):
        """计算回撤持续期;数据异常/非有限返 None 未评估,不假零 [0]。"""
        try:
            import math as _m, numbers as _numbers
            durations = []
            current_duration = 0

            for dd in drawdown_series:
                if isinstance(dd, bool) or not isinstance(dd, _numbers.Real) \
                        or not _m.isfinite(float(dd)):
                    return None
                if dd < 0:
                    current_duration += 1
                else:
                    if current_duration > 0:
                        durations.append(current_duration)
                        current_duration = 0

            # 处理最后一个回撤期
            if current_duration > 0:
                durations.append(current_duration)

            return durations if durations else [0]
        except Exception:
            return None

    def _render_trading_charts(self):
        """渲染交易分析图表"""
        if not st.session_state.backtest_results:
            st.info("暂无回测结果，请先开始回测")
            return

        latest_result = _latest_backtest_result(st.session_state.backtest_results)
        backtest_df = latest_result.get('backtest_result', pd.DataFrame())

        if backtest_df.empty:
            st.warning("回测结果为空")
            return

        # 创建交易分析图表
        fig = make_subplots(
            rows=2, cols=2,
            subplot_titles=["持仓变化", "交易信号", "资金曲线", "收益分布"],
            specs=[[{"secondary_y": False}, {"secondary_y": False}],
                   [{"secondary_y": False}, {"secondary_y": False}]]
        )

        # 持仓变化
        if 'position' in backtest_df.columns:
            fig.add_trace(
                go.Scatter(
                    x=backtest_df.index,
                    y=backtest_df['position'],
                    name="持仓变化",
                    line=dict(color=self.theme["accent_green"], width=2)
                ),
                row=1, col=1
            )

        # 交易信号
        if 'trades' in backtest_df.columns:
            buy_signals = backtest_df[backtest_df['trades'] == 1]
            sell_signals = backtest_df[backtest_df['trades'] == -1]

            if not buy_signals.empty:
                fig.add_trace(
                    go.Scatter(
                        x=buy_signals.index,
                        y=[1] * len(buy_signals),
                        mode='markers',
                        name="买入信号",
                        marker=dict(
                            color=self.theme["accent_green"], size=10, symbol='triangle-up')
                    ),
                    row=1, col=2
                )

            if not sell_signals.empty:
                fig.add_trace(
                    go.Scatter(
                        x=sell_signals.index,
                        y=[-1] * len(sell_signals),
                        mode='markers',
                        name="卖出信号",
                        marker=dict(
                            color=self.theme["accent_red"], size=10, symbol='triangle-down')
                    ),
                    row=1, col=2
                )

        # 资金曲线
        if 'capital' in backtest_df.columns:
            fig.add_trace(
                go.Scatter(
                    x=backtest_df.index,
                    y=backtest_df['capital'],
                    name="资金曲线",
                    line=dict(color=self.theme["accent_blue"], width=2)
                ),
                row=2, col=1
            )

        # 收益分布
        if 'returns' in backtest_df.columns:
            returns = backtest_df['returns'].dropna()
            if not returns.empty:
                fig.add_trace(
                    go.Histogram(
                        x=returns * 100,
                        name="收益分布",
                        marker_color=self.theme["accent_purple"],
                        opacity=0.7
                    ),
                    row=2, col=2
                )

        # 更新布局
        fig.update_layout(
            height=600,
            showlegend=True,
            title_text="交易分析仪表板",
            plot_bgcolor=self.theme["background"],
            paper_bgcolor=self.theme["background"],
            font_color=self.theme["text_primary"]
        )

        st.plotly_chart(fig, use_container_width=True)

    def _render_performance_analysis_charts(self):
        """渲染性能分析图表"""
        if not st.session_state.backtest_results:
            st.info("暂无回测结果，请先开始回测")
            return

        latest_result = _latest_backtest_result(st.session_state.backtest_results)
        performance_metrics = latest_result.get('performance_metrics', {})

        # 创建性能分析图表
        col1, col2 = st.columns(2)

        with col1:
            # 执行时间分析
            execution_time = performance_metrics.get('execution_time', 0)
            st.metric("执行时间", f"{execution_time:.3f}秒")

            # 内存使用分析
            memory_usage = performance_metrics.get('memory_usage', 0)
            st.metric("内存使用", f"{memory_usage:.2f}MB")

        with col2:
            # CPU使用?
            cpu_usage = performance_metrics.get('cpu_usage', 0)
            st.metric("CPU使用率", f"{cpu_usage:.1f}%")

            # 向量化比?
            vectorization_ratio = performance_metrics.get(
                'vectorization_ratio', 0)
            st.metric("向量化比率", f"{vectorization_ratio:.2%}")

        # 性能趋势图
        if st.session_state.monitoring_data:
            df = pd.DataFrame(st.session_state.monitoring_data)
            if 'execution_time' in df.columns:
                fig = go.Figure()
                fig.add_trace(
                    go.Scatter(
                        x=df.index,
                        y=df['execution_time'],
                        name="执行时间",
                        line=dict(color=self.theme["accent_blue"], width=2)
                    )
                )

                fig.update_layout(
                    title="性能趋势分析",
                    xaxis_title="时间",
                    yaxis_title="执行时间(秒)",
                    plot_bgcolor=self.theme["background"],
                    paper_bgcolor=self.theme["background"],
                    font_color=self.theme["text_primary"]
                )

                st.plotly_chart(fig, use_container_width=True)

    def _render_real_time_monitor(self):
        """渲染实时监控面板"""
        st.markdown('<h3 class="sub-title"> 实时监控</h3>',
                    unsafe_allow_html=True)

        # 监控状态
        if self.is_running:
            st.success("实时监控运行中")
        else:
            st.error("实时监控已停止")

        # 最新指标
        if st.session_state.monitoring_data:
            latest_data = _latest_monitoring_data(st.session_state.monitoring_data)

            # 实时指标显示
            col1, col2 = st.columns(2)

            with col1:
                current_return = latest_data.get('current_return')
                color = "green" if (current_return or 0) >= 0 else "red"
                st.markdown(f"**当前收益:** :{color}[{current_return:.2%}]" if isinstance(current_return,(int,float)) and current_return==current_return else "**当前收益:** --")
                sharpe = latest_data.get('sharpe_ratio')
                st.markdown(f"**Sharpe比率:** {sharpe:.3f}" if isinstance(sharpe,(int,float)) and sharpe==sharpe else "**Sharpe比率:** --")

            with col2:
                import math as _m
                _missing=[k for k in ('current_drawdown','sharpe_ratio','volatility')
                  if not (isinstance(latest_data.get(k),(int,float)) and not isinstance(latest_data.get(k),bool) and _m.isfinite(latest_data.get(k)))]
                if _missing:
                    st.warning(f"监控指标未评估(缺失/非有限:{','.join(_missing)}),不得当无预警")
                drawdown = latest_data.get('current_drawdown')
                st.markdown(f"**当前回撤:** :red[{drawdown:.2%}]" if isinstance(drawdown,(int,float)) and drawdown==drawdown else "**当前回撤:** --")
                volatility = latest_data.get('volatility')
                st.markdown(f"**波动率:** {volatility:.2%}" if isinstance(volatility,(int,float)) and not isinstance(volatility,bool) and volatility==volatility else "**波动率:** --")

        # 监控历史
        if len(st.session_state.monitoring_data) > 1:
            df = pd.DataFrame(
                st.session_state.monitoring_data[-20:])  # 显示最近20个数据点

            # 简化的实时图表
            fig = go.Figure()
            fig.add_trace(
                go.Scatter(
                    x=df.index,
                    y=df['cumulative_return'] * 100,
                    name="累积收益",
                    line=dict(color=self.theme["accent_green"], width=2)
                )
            )

            fig.update_layout(
                height=300,
                title="实时收益曲线",
                showlegend=False,
                plot_bgcolor=self.theme["background"],
                paper_bgcolor=self.theme["background"],
                font_color=self.theme["text_primary"],
                margin=dict(l=0, r=0, t=30, b=0)
            )

            st.plotly_chart(fig, use_container_width=True)

    def _render_alerts_panel(self):
        """渲染预警面板"""
        st.markdown('<h3 class="sub-title"> 预警中心</h3>',
                    unsafe_allow_html=True)

        # 获取当前预警
        current_alerts = self._get_current_alerts()

        if not current_alerts:
            st.info("暂无预警信息")
            return

        # 显示预警
        for alert in current_alerts[-5:]:  # 显示最近5个预警
            level = alert.get('level', 'info')
            message = alert.get('message', '')
            timestamp = alert.get('timestamp', datetime.now())

            if level == 'critical':
                alert_class = 'alert-critical'
                icon = ''
            elif level == 'warning':
                alert_class = 'alert-warning'
                icon = ''
            else:
                alert_class = 'alert-info'
                icon = 'ℹ'

            st.markdown(f'''
            <div class="{alert_class}">
                <strong>{icon} {level.upper()}</strong><br>
                {message}<br>
                <small>{timestamp.strftime("%H:%M:%S")}</small>
            </div>
            ''', unsafe_allow_html=True)

    def _get_current_alerts(self) -> List[Dict]:
        """获取当前预警信息"""
        alerts = []

        if not st.session_state.monitoring_data:
            # 无数据=未评估,不得显示暂无预警冒充无风险
            return [{'level': 'info', 'message': '监控数据未评估（暂无数据）',
                     'timestamp': datetime.now()}]
        latest_data = _latest_monitoring_data(st.session_state.monitoring_data)
        _ts = latest_data.get('timestamp')
        import math as _m
        if _ts is None:
            return [{'level': 'warning', 'message': '监控数据无时间戳,新鲜度未评估', 'timestamp': datetime.now()}]
        try:
            _age = (datetime.now() - _ts).total_seconds()
        except Exception:
            _age = None
        if _age is None or _age < 0 or _age > 120:
            return [{'level': 'warning', 'message': f'监控数据陈旧/时间异常(age={_age}),预警未评估', 'timestamp': _ts}]

        # iter178: 指标缺失/坏值=未评估,不得返空洗成暂无预警
        _missing=[_k for _k in ('current_drawdown','sharpe_ratio','volatility')
                  if isinstance(latest_data.get(_k),bool) or not isinstance(latest_data.get(_k),(int,float)) or not _m.isfinite(latest_data.get(_k))]
        if _missing:
            alerts.append({'level':'warning','message':f'监控指标未评估: {",".join(_missing)}','timestamp':_ts})
        drawdown = latest_data.get('current_drawdown')
        if isinstance(drawdown,(int,float)) and not isinstance(drawdown,bool) and _m.isfinite(drawdown) and abs(drawdown) > 0.1:
            alerts.append({
                'level': 'critical' if abs(drawdown) > 0.2 else 'warning',
                'message': f'回撤过大: {abs(drawdown):.2%}',
                'timestamp': _ts
            })
        sharpe = latest_data.get('sharpe_ratio')
        if isinstance(sharpe,(int,float)) and not isinstance(sharpe,bool) and _m.isfinite(sharpe) and sharpe < 0:
            alerts.append({
                'level': 'warning',
                'message': f'Sharpe比率为负: {sharpe:.3f}',
                'timestamp': _ts
            })
        volatility = latest_data.get('volatility')
        if isinstance(volatility,(int,float)) and not isinstance(volatility,bool) and _m.isfinite(volatility) and volatility > 0.3:
            alerts.append({
                'level': 'warning',
                'message': f'波动率过高: {volatility:.2%}',
                'timestamp': _ts
            })
        return alerts

    def _start_backtest(self, initial_capital: float, position_size: float,
                        commission_pct: float, professional_level: str, performance_level: str):
        """开始回测"""
        try:
            st.info("正在启动回测...")

            monitoring_level = st.session_state.get('_monitoring_level', 'REAL_TIME')
            backtest_result = self._run_backtest(
                initial_capital, position_size, commission_pct,
                professional_level, performance_level, monitoring_level)

            import uuid as _uuid
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f") + '_' + _uuid.uuid4().hex[:8]
            st.session_state.backtest_results[timestamp] = backtest_result
            if backtest_result.get('_error'):
                st.session_state.monitor = None  # 失败不留旧monitor冒充本次
            elif st.session_state.get('monitor') is not None:
                self._start_real_time_monitoring()

            _shown_warning = False
            if backtest_result.get('_error'):
                st.warning(f"回测完成但存在问题: {backtest_result.get('_error')}")
                _shown_warning = True
            if backtest_result.get('_warning') or backtest_result.get('_degraded'):
                st.warning(backtest_result.get('_warning')
                           or '回测结果已降级(degraded),请查看警告明细')
                _shown_warning = True
            if backtest_result.get('_monitor_error'):
                st.warning(f"回测完成但实时监控未启动: {backtest_result.get('_monitor_error')}")
                _shown_warning = True
            if not _shown_warning:
                st.success("回测启动成功！")

        except Exception as e:
            st.error(f"回测启动失败: {str(e)}")
            logger.error(f"回测启动失败: {e}")

    def _run_backtest(self, initial_capital: float, position_size: float,
                    commission_pct: float, professional_level: str,
                    performance_level: str, monitoring_level: str) -> Dict:
        """运行真实回测引擎"""

        level_map = {
            "RETAIL": BacktestLevel.BASIC,
            "INSTITUTIONAL": BacktestLevel.INSTITUTIONAL,
            "HEDGE_FUND": BacktestLevel.PROFESSIONAL,
            "INVESTMENT_BANK": BacktestLevel.INVESTMENT_BANK
        }
        backtest_level = level_map.get(professional_level, BacktestLevel.PROFESSIONAL)

        perf_level_map = {
            "STANDARD": PerformanceLevel.STANDARD,
            "HIGH": PerformanceLevel.HIGH,
            "ULTRA": PerformanceLevel.ULTRA,
            "EXTREME": PerformanceLevel.EXTREME
        }
        perf_level = perf_level_map.get(performance_level, PerformanceLevel.ULTRA)

        mon_level_map = {
            "BASIC": MonitoringLevel.BASIC,
            "STANDARD": MonitoringLevel.STANDARD,
            "ADVANCED": MonitoringLevel.ADVANCED,
            "REAL_TIME": MonitoringLevel.REAL_TIME
        }
        mon_level = mon_level_map.get(monitoring_level, MonitoringLevel.REAL_TIME)

        try:
            engine = UnifiedBacktestEngine(backtest_level=backtest_level)
            st.session_state.backtest_engine = engine

            data = st.session_state.get('backtest_data')
            if data is None or (isinstance(data, pd.DataFrame) and data.empty):
                logger.warning("无可用的回测数据，返回空结果")
                return {
                    'backtest_result': pd.DataFrame(),
                    'risk_metrics': UnifiedRiskMetrics(),
                    'performance_metrics': {
                        'execution_time': 0.0,
                        'memory_usage': 0.0,
                        'cpu_usage': 0.0,
                        'vectorization_ratio': 0.0
                    },
                    'trade_statistics': {
                        'total_trades': 0,
                        'win_rate': None,
                        'profit_factor': None,
                        'assessed': False
                    },
                    '_warning': '无可用的回测数据，请先加载数据后重试'
                }

            signal_col = 'signal' if 'signal' in data.columns else None
            price_col = 'close' if 'close' in data.columns else None

            if signal_col is None or price_col is None:
                logger.warning("数据缺少必需的signal或close列")
                return {
                    'backtest_result': data if isinstance(data, pd.DataFrame) else pd.DataFrame(),
                    'risk_metrics': UnifiedRiskMetrics(),
                    'performance_metrics': {
                        'execution_time': 0.0,
                        'memory_usage': 0.0,
                        'cpu_usage': 0.0,
                        'vectorization_ratio': 0.0
                    },
                    'trade_statistics': {
                        'total_trades': 0,
                        'win_rate': None,
                        'profit_factor': None,
                        'assessed': False
                    },
                    '_warning': '数据缺少必需的signal或close列，请检查数据格式'
                }

            t_start = time.perf_counter()

            engine_result = engine.run_backtest(
                data=data,
                signal_col=signal_col,
                price_col=price_col,
                initial_capital=initial_capital,
                position_size=position_size,
                commission_pct=commission_pct
            )

            backtest_df = engine.results.copy() if engine.results is not None else None
            if backtest_df is not None:
                if 'trades' not in backtest_df.columns:
                    backtest_df['trades'] = np.nan  # 无真实成交记录未评估,不以signal冒充trades
                    backtest_df.attrs['trades_assessed'] = False
            else:
                backtest_df = pd.DataFrame()

            risk_metrics = engine.metrics if engine.metrics is not None else UnifiedRiskMetrics()

            try:
                optimizer = UltraPerformanceOptimizer(performance_level=perf_level)
                opt_result, perf_metrics = optimizer.optimize_backtest(
                    data,
                    initial_capital=initial_capital,
                    position_size=position_size,
                    commission_pct=commission_pct
                )
                # R3: Ultra core has no market-rule gating; overwriting the
                # unified-engine result made chart and metrics use different
                # rules. Keep unified result; Ultra is perf benchmark only.
                _ = opt_result
                if 'trades' not in backtest_df.columns:
                    backtest_df['trades'] = np.nan
                    backtest_df.attrs['trades_assessed'] = False
                performance_metrics = {
                    'execution_time': perf_metrics.execution_time,
                    'memory_usage': perf_metrics.memory_usage,
                    'cpu_usage': perf_metrics.cpu_utilization,
                    'vectorization_ratio': None, 'parallel_efficiency_estimated': perf_metrics.parallel_efficiency
                }
            except Exception as e:
                logger.warning(f"UltraPerformanceOptimizer执行失败，使用直接测量: {e}")
                execution_time = time.perf_counter() - t_start
                performance_metrics = {
                    'execution_time': execution_time,
                    'memory_usage': psutil.virtual_memory().percent,
                    'cpu_usage': psutil.cpu_percent(interval=None),
                    'vectorization_ratio': None  # 异常未测,不编造满分
                }

            trade_stats = {
                'total_trades': engine_result.get('total_trades', 0) if isinstance(engine_result, dict) else 0,
                'win_rate': risk_metrics.win_rate,
                'profit_factor': risk_metrics.profit_factor
            }

            _monitor_error = None
            try:
                monitor = RealTimeBacktestMonitor(monitoring_level=mon_level)
                _started = monitor.start_monitoring(engine, data,
                                         initial_capital=initial_capital,
                                         position_size=position_size,
                                         commission_pct=commission_pct,
                                         signal_col=signal_col,
                                         price_col=price_col)
                if _started is False:
                    raise RuntimeError(getattr(monitor, 'last_start_error', None) or 'monitor_start_failed')
                st.session_state.monitor = monitor
                logger.info(f"RealTimeBacktestMonitor已启动，级别: {mon_level.value}")
            except Exception as e:
                _monitor_error = str(e)
                st.session_state.monitor = None
                logger.warning(f"RealTimeBacktestMonitor启动失败: {e}")

            _result = {
                'backtest_result': backtest_df,
                'risk_metrics': risk_metrics,
                'performance_metrics': performance_metrics,
                'trade_statistics': trade_stats
            }
            # 引擎降级/警告不得吞掉恒报成功:透传 degraded/warnings
            _eng_warnings = []
            _eng_degraded = False
            if isinstance(engine_result, dict):
                _raw_w = engine_result.get('warnings')
                if isinstance(_raw_w, (list, tuple)):
                    _eng_warnings = [str(_w) for _w in _raw_w
                                     if _w is not None and str(_w).strip()]
                elif _raw_w is not None and str(_raw_w).strip():
                    _eng_warnings = [str(_raw_w)]
                _raw_d = engine_result.get('degraded')
                try:
                    from core.bool_parsing import strict_bool as _sb
                    _eng_degraded = _sb(_raw_d, default=False) if _raw_d is not None else False
                except Exception:
                    _eng_degraded = bool(_raw_d)
            if _eng_degraded or _eng_warnings:
                _result['_degraded'] = True
                _result['degraded'] = True
                _result['warnings'] = list(_eng_warnings)
                _result['_warning'] = (
                    '回测完成但结果已降级/存在警告: '
                    + ('; '.join(_eng_warnings) if _eng_warnings else 'degraded=True'))
                logger.warning(_result['_warning'])
            if _monitor_error:
                _result['_monitor_error'] = _monitor_error
            return _result

        except Exception as e:
            logger.error(f"运行回测失败: {e}")
            return {
                'backtest_result': pd.DataFrame(),
                'risk_metrics': UnifiedRiskMetrics(),
                'performance_metrics': {
                    'execution_time': 0.0,
                    'memory_usage': 0.0,
                    'cpu_usage': 0.0,
                    'vectorization_ratio': 0.0
                },
                'trade_statistics': {
                    'total_trades': 0,
                    'win_rate': 0.0,
                    'profit_factor': 0.0
                },
                '_error': str(e)
            }

    def _start_real_time_monitoring(self):
        """启动实时监控"""
        if self.is_running:
            return
        if getattr(self, 'update_thread', None) is not None and self.update_thread.is_alive():
            self.last_monitor_error = '旧监控线程未确认停止,拒绝双开'
            return
        if st.session_state.get('monitor') is None:
            self.last_monitor_error = '无monitor,实时监控未启动'
            return

        def monitoring_loop():
            """监控循环"""
            while self.is_running:
                try:
                    monitor = st.session_state.get('monitor')
                    if monitor is not None and monitor.is_monitoring:
                        latest_metrics = monitor.get_latest_metrics()
                        _last_ts = (st.session_state.monitoring_data[-1].get('timestamp')
                                    if st.session_state.monitoring_data else None)
                        if latest_metrics is not None and latest_metrics.timestamp != _last_ts:
                            monitoring_data = {
                                'timestamp': latest_metrics.timestamp,
                                'current_return': latest_metrics.current_return,
                                'cumulative_return': latest_metrics.cumulative_return,
                                'current_drawdown': latest_metrics.current_drawdown,
                                'max_drawdown': latest_metrics.max_drawdown,
                                'sharpe_ratio': latest_metrics.sharpe_ratio,
                                'volatility': latest_metrics.volatility,
                                'var_95': latest_metrics.var_95,
                                'execution_time': latest_metrics.execution_time
                            }

                            st.session_state.monitoring_data.append(monitoring_data)

                            if len(st.session_state.monitoring_data) > 1000:
                                st.session_state.monitoring_data = st.session_state.monitoring_data[-1000:]

                    time.sleep(2)

                except Exception as e:
                    logger.error(f"监控循环异常: {e}")
                    self.is_running = False
                    self.last_monitor_error = str(e)
                    break

        self.update_thread = threading.Thread(
            target=monitoring_loop, daemon=True)
        try:
            self.is_running = True
            self.update_thread.start()
            if not self.update_thread.is_alive():
                self.is_running = False
                raise RuntimeError('监控线程启动后立即退出')
        except Exception as e:
            self.is_running = False
            self.last_monitor_error = str(e)
            raise

    def _stop_monitoring(self):
        """停止监控; 未确认停止保留引用并标停止中,不报已停止"""
        self.is_running = False
        _ok = True
        if self.update_thread and self.update_thread.is_alive():
            self.update_thread.join(timeout=1)
            if self.update_thread.is_alive():
                _ok = False
                logger.warning("监控线程未在超时内退出(停止中)")

        monitor = st.session_state.get('monitor')
        if monitor is not None and monitor.is_monitoring:
            try:
                if monitor.stop_monitoring() is False:
                    _ok = False
                    logger.warning("RealTimeBacktestMonitor停止未确认(停止中)")
                else:
                    logger.info("RealTimeBacktestMonitor已停止")
            except Exception as e:
                _ok = False
                logger.warning(f"停止RealTimeBacktestMonitor失败: {e}")
            if _ok:
                st.session_state.monitor = None
        self.monitor_stopping = not _ok
        return _ok

    def run(self):
        """运行UI系统"""
        self.render_main_dashboard()


def create_professional_ui(theme: str = "dark") -> ProfessionalUISystem:
    """创建专业UI系统实例"""
    return ProfessionalUISystem(theme)


def run_professional_ui():
    """运行专业UI系统"""
    ui_system = create_professional_ui()
    ui_system.run()


if __name__ == "__main__":
    run_professional_ui()
