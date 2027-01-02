from loguru import logger
"""
交易控件模块 - 重构版本

使用服务容器获取交易服务，符合插件架构原则
"""
from typing import Dict, Any, List, Optional
from PyQt5.QtWidgets import *
from PyQt5.QtCore import pyqtSignal, Qt, QTimer
from PyQt5.QtGui import QColor
import traceback
import time
from datetime import datetime
from PyQt5.QtWebEngineWidgets import QWebEngineView
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
import pandas as pd
import plotly.graph_objs as go
import plotly.io as pio

from utils.config_manager import ConfigManager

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
            logger.warning(f"导入主题管理器失败: {e}")
# log_structured已替换为直接的logger调用
from core.containers import get_service_container
from core.utils.user_error import show_user_error
from core.cache_freshness import is_fresh_ts

def _trade_fee(amount, is_sell):
    """本地交易记录费用: CostModel 全口径 (佣金万2.5最低5元+印花0.05%仅卖+过户万0.1)。
    此前只算 amount*0.0003, 小额单漏最低佣金、卖出漏印花税。"""
    try:
        from core.cost_model import DEFAULT_COST_MODEL
        return DEFAULT_COST_MODEL.fees(amount, is_sell=is_sell).total
    except Exception:
        return max(amount * 0.00025, 5.0) + (amount * 0.0005 if is_sell else 0.0) + amount * 0.00001



def _resolve_stock_code(stock_info):
    """code/stock/symbol 身份别名全量互核,返回 (代码或None, 错误说明)。

    无身份键不得拿任意首值(如 name)当代码;多别名不一致拒绝;
    空值视为缺失,非字符串身份值拒绝不强转(防前导零丢失串号)。
    纯字符串输入按代码本身处理(既有调用兼容)。
    """
    from core.symbol_identity import identity_conflict, is_valid_identity_value
    if isinstance(stock_info, str):
        code = stock_info.strip()
        if not code:
            return None, '股票代码为空'
        if not is_valid_identity_value(code):
            return None, f'股票代码非法: {code!r}'
        return code, ''
    if not isinstance(stock_info, dict):
        return None, f'股票信息类型非法: {type(stock_info).__name__}'
    values = []
    for key in ('code', 'stock', 'symbol'):
        if key not in stock_info:
            continue
        value = stock_info[key]
        if value is None or (isinstance(value, str) and not value.strip()):
            continue  # 空别名视为缺失
        if not isinstance(value, str):
            return None, f'身份字段 {key} 必须是字符串: {value!r}'
        values.append(value.strip())
    if not values:
        return None, '股票信息缺少 code/stock/symbol 身份字段'
    # 等价形式(600000/600000.SH/SH600000)不误杀,市场冲突/占位词拒绝
    if identity_conflict(values):
        return None, f'身份字段冲突 code/stock/symbol 不一致: {values}'
    return values[0], ''

# iter220B: 现价新鲜度上限与 AssetService._validate_quote 对齐(15 分钟)
QUOTE_MAX_AGE_SECONDS = 15 * 60


def _validate_fresh_quote(target_stock, quote):
    """新鲜+身份互核的实时 quote 才可作现价,返回 float|None。

    身份别名须与目标一致且至少一个在场;价格别名互核;多时间别名互核
    且新鲜;degraded/partial/stale 标记拒绝。历史 close 不在此列。
    """
    import math as _math
    if not isinstance(quote, dict) or not target_stock:
        return None
    from core.bool_parsing import strict_bool as _sb
    for _k in ('degraded', 'partial', 'stale', 'is_degraded'):
        if _sb(quote.get(_k)):
            return None
    if quote.get('error'):
        return None
    _status = str(quote.get('status') or '').strip().lower()
    if _status in ('degraded', 'partial', 'stale', 'error', 'failed'):
        return None
    _qs = quote.get('_quote_status')
    if _qs is not None and str(_qs).strip().lower() != 'fresh':
        return None
    # 身份互核
    from core.symbol_identity import symbols_match
    _ids = []
    for _k in ('symbol', 'code', 'stock_code', 'ts_code', 'ticker'):
        if _k not in quote:
            continue
        _v = quote[_k]
        if _v is None or (isinstance(_v, float) and _v != _v) \
                or (isinstance(_v, str) and not _v.strip()):
            continue
        if isinstance(_v, bool) or not isinstance(_v, (str, int)):
            return None
        _ids.append(_v)
    if not _ids or any(not symbols_match(_v, target_stock) for _v in _ids):
        return None
    # 价格别名互核(不含 close:历史收盘不得冒充现价)
    _prices = []
    for _k in ('price', 'current_price', 'last_price', 'now_price'):
        if _k not in quote or quote[_k] is None:
            continue
        _v = quote[_k]
        if isinstance(_v, bool):
            return None
        try:
            _f = float(_v)
        except (TypeError, ValueError):
            return None
        if not _math.isfinite(_f) or _f <= 0:
            return None
        _prices.append(_f)
    if not _prices or any(abs(_p - _prices[0]) > 1e-9 for _p in _prices):
        return None
    # 多时间别名互核+新鲜度
    _times = []
    for _k in ('timestamp', 'datetime', 'time', 'date', 'trade_date'):
        if _k not in quote:
            continue
        _v = quote[_k]
        if _v is None or (isinstance(_v, float) and _v != _v) \
                or (isinstance(_v, str) and not _v.strip()):
            continue
        if isinstance(_v, bool):
            return None
        try:
            if isinstance(_v, (int, float)):
                _sec = float(_v) / 1000.0 if float(_v) > 1e12 else float(_v)
                if not (1e8 < _sec < 4e10):
                    return None
                _dt = datetime.fromtimestamp(_sec)
            else:
                _ts = pd.to_datetime(_v, errors='raise')
                if _ts is None or pd.isna(_ts):
                    return None
                _dt = _ts.to_pydatetime()
                if _dt.tzinfo is not None:
                    _dt = _dt.astimezone().replace(tzinfo=None)
        except Exception:
            return None
        _times.append((_dt, _k in ('date', 'trade_date')))
    if not _times:
        return None  # 无源时间不得作现价
    for _i in range(len(_times)):
        for _j in range(_i + 1, len(_times)):
            (_a, _ao), (_b, _bo) = _times[_i], _times[_j]
            if _ao or _bo:
                if _a.date() != _b.date():
                    return None
            elif abs((_a - _b).total_seconds()) > 1:
                return None
    _dt = next((d for d, o in _times if not o), _times[0][0])
    _age = (datetime.now() - _dt).total_seconds()
    if _age < -300 or _age > QUOTE_MAX_AGE_SECONDS:
        return None
    return _prices[0]


def _fresh_price_from_realtime(target_stock, data):
    """实时结果(dict/list/DataFrame)逐行校验,取最新新鲜行价格。"""
    if data is None:
        return None
    _attrs = getattr(data, 'attrs', {}) or {}
    if isinstance(_attrs, dict):
        from core.bool_parsing import strict_bool as _sb
        if _attrs.get('error') or any(
                _sb(_attrs.get(_k))
                for _k in ('degraded', 'partial', 'stale', 'is_degraded')):
            return None
    if isinstance(data, dict):
        # {symbol: quote} 或单行 quote
        if target_stock in data:
            return _validate_fresh_quote(target_stock, data[target_stock])
        # 键为等价形式(600000.SH)时互核键身份
        from core.symbol_identity import symbols_match
        _keys = [k for k in data if isinstance(k, str)
                 and symbols_match(k, target_stock)]
        if len(_keys) == 1:
            return _validate_fresh_quote(target_stock, data[_keys[0]])
        if _keys:
            return None
        return _validate_fresh_quote(target_stock, data)
    if isinstance(data, (list, tuple)):
        rows = list(data)
    elif hasattr(data, 'to_dict'):
        if getattr(data, 'empty', True):
            return None
        rows = data.to_dict('records')
    else:
        return None
    if not rows or any(not isinstance(r, dict) for r in rows):
        return None
    # 逐行身份互核,取最新时刻行校验新鲜度(对齐 AssetService 口径)
    from core.symbol_identity import symbols_match as _sm
    _stamped = []
    for _r in rows:
        _ids = [_r[_k] for _k in ('symbol', 'code', 'stock_code',
                                  'ts_code', 'ticker')
                if _r.get(_k) not in (None, '')]
        if not _ids or any(not _sm(_v, target_stock) for _v in _ids):
            return None
        _dt = None
        for _k in ('timestamp', 'datetime', 'time', 'date', 'trade_date'):
            _v = _r.get(_k)
            if _v in (None, ''):
                continue
            try:
                if isinstance(_v, (int, float)) and not isinstance(_v, bool):
                    _sec = float(_v) / 1000.0 if float(_v) > 1e12 else float(_v)
                    _dt = datetime.fromtimestamp(_sec)
                else:
                    _ts = pd.to_datetime(_v, errors='raise')
                    _dt = _ts.to_pydatetime()
                    if _dt.tzinfo is not None:
                        _dt = _dt.astimezone().replace(tzinfo=None)
            except Exception:
                return None
            break
        if _dt is None:
            return None
        _stamped.append((_dt, _r))
    _latest = max(_d for _d, _r in _stamped)
    _winners = [_r for _d, _r in _stamped if _d == _latest]
    _prices = [_validate_fresh_quote(target_stock, _r) for _r in _winners]
    if any(_p is None for _p in _prices):
        return None
    if any(abs(_p - _prices[0]) > 1e-9 for _p in _prices):
        return None  # 重复最新时刻价格冲突拒绝
    return _prices[0]

class AnalysisStep:
    def __init__(self, step_id: str, name: str):
        self.step_id = step_id
        self.name = name
        self.status = 'pending'  # pending, running, success, failed
        self.start_time = None
        self.end_time = None
        self.duration = None
        self.log = ''
        self.error = ''

    def start(self):
        self.status = 'running'
        self.start_time = time.time()

    def finish(self, success=True, log='', error=''):
        self.status = 'success' if success else 'failed'
        self.end_time = time.time()
        self.duration = self.end_time - self.start_time if self.start_time else None
        self.log = log
        self.error = error


class AnalysisProcessManager:
    def __init__(self):
        self.steps: List[AnalysisStep] = []
        self.history: List[List[AnalysisStep]] = []
        self.current_index = -1

    def add_step(self, step: AnalysisStep):
        self.steps.append(step)

    def start_step(self, step_id: str):
        step = self.get_step(step_id)
        if step:
            step.start()

    def finish_step(self, step_id: str, success=True, log='', error=''):
        step = self.get_step(step_id)
        if step:
            step.finish(success, log, error)

    def get_step(self, step_id: str) -> Optional[AnalysisStep]:
        for s in self.steps:
            if s.step_id == step_id:
                return s
        return None

    def reset(self):
        if self.steps:
            self.history.append(self.steps)
        self.steps = []
        self.current_index += 1

    def get_history(self):
        import copy as _c; return _c.deepcopy(self.history)


class TradingWidget(QWidget):
    """交易控件类 - 重构版本"""

    # 定义信号
    strategy_changed = pyqtSignal(str)  # 策略变更信号
    trade_executed = pyqtSignal(dict)
    error_occurred = pyqtSignal(str)  # 错误信号
    analysis_progress = pyqtSignal(dict)  # 进度信号，dict包含step_id、status、msg、耗时等

    def __init__(self, config_manager: Optional[ConfigManager] = None):
        """初始化交易控件

        Args:
            config_manager: Optional ConfigManager instance to use
        """
        super().__init__()

        # 服务依赖
        self.service_container = get_service_container()
        self._trading_service = None
        self._trading_controller = None
        self._unified_data_manager = None
        self._trading_confirmation_service = None

        # 初始化基本属性
        self.current_stock = None
        self.current_signals = []
        self.current_positions = []
        # 纯Loguru架构，移除log_manager依赖
        self.config_manager = config_manager or ConfigManager()
        
        # 延迟导入并初始化主题管理器
        _import_theme_manager()
        self.theme_manager = None
        if THEME_MANAGER_AVAILABLE:
            try:
                self.theme_manager = get_theme_manager(self.config_manager)
            except Exception as e:
                logger.warning(f"获取ThemeManager失败: {e}")
        
        self.process_manager = AnalysisProcessManager()
        self._position_price_timer = None

        try:
            # 初始化服务
            self._initialize_services()

            # 初始化UI
            self.init_ui()

            # 初始化持仓价格定时刷新器
            self._init_position_price_timer()

            # 连接信号
            self.connect_signals()

            logger.info("trading_widget_init", status="success")

        except Exception as e:
            error_msg = f"初始化交易控件失败: {str(e)}"
            logger.error(error_msg)
            logger.error(traceback.format_exc())
            self.error_occurred.emit(error_msg)

    def _initialize_services(self):
        """初始化服务依赖"""
        try:
            # 初始化交易服务
            from core.services.trading_service import TradingService
            self._trading_service = self.service_container.resolve(TradingService)
            if self._trading_service:
                logger.info("交易服务初始化成功")
            else:
                logger.warning("交易服务初始化失败")

            # 初始化交易控制器
            from core.trading_controller import TradingController
            self._trading_controller = self.service_container.resolve(TradingController)
            if self._trading_controller:
                logger.info("交易控制器初始化成功")
            else:
                logger.warning("交易控制器初始化失败")

            # 初始化统一数据管理器
            from core.services.unified_data_manager import UnifiedDataManager
            self._unified_data_manager = self.service_container.resolve(UnifiedDataManager)
            if self._unified_data_manager:
                logger.info("统一数据管理器初始化成功")
            else:
                logger.warning("统一数据管理器初始化失败")

            # 初始化交易确认与风控服务
            from core.services.trading_confirmation_service import TradingConfirmationService
            self._trading_confirmation_service = self.service_container.resolve(TradingConfirmationService)
            if self._trading_confirmation_service:
                logger.info("交易确认与风控服务初始化成功")
            else:
                logger.warning("交易确认与风控服务初始化失败")

        except Exception as e:
            logger.error(f"服务初始化失败: {e}")

    def init_ui(self):
        """初始化UI"""
        try:
            layout = QVBoxLayout(self)

            # 创建策略选择组
            strategy_group = QGroupBox("交易策略")
            strategy_layout = QVBoxLayout(strategy_group)

            self.strategy_combo = QComboBox()
            self.strategy_combo.addItems([
                "MA策略", "MACD策略", "RSI策略", "布林带策略",
                "KDJ策略", "形态分析策略", "自定义策略"
            ])
            strategy_layout.addWidget(self.strategy_combo)

            # 创建参数设置组
            params_group = QGroupBox("参数设置")
            params_layout = QFormLayout(params_group)

            # 创建交易按钮
            buttons_layout = QHBoxLayout()

            self.buy_button = QPushButton("买入")
            self.buy_button.clicked.connect(self.execute_buy)
            buttons_layout.addWidget(self.buy_button)

            self.sell_button = QPushButton("卖出")
            self.sell_button.clicked.connect(self.execute_sell)
            buttons_layout.addWidget(self.sell_button)

            self.cancel_button = QPushButton("撤单")
            self.cancel_button.clicked.connect(self.cancel_order)
            buttons_layout.addWidget(self.cancel_button)

            # 添加到布局
            layout.addWidget(strategy_group)
            layout.addWidget(params_group)
            layout.addLayout(buttons_layout)

            # 创建分析操作按钮
            analysis_buttons_layout = QHBoxLayout()
            self.signal_btn = QPushButton("计算信号")
            analysis_buttons_layout.addWidget(self.signal_btn)
            self.backtest_btn = QPushButton("运行回测")
            analysis_buttons_layout.addWidget(self.backtest_btn)
            layout.addLayout(analysis_buttons_layout)

            # 创建策略参数输入控件
            strategy_params_group = QGroupBox("策略参数")
            strategy_params_layout = QFormLayout(strategy_params_group)

            self.ma_short_spin = QSpinBox()
            self.ma_short_spin.setRange(2, 120)
            self.ma_short_spin.setValue(5)
            strategy_params_layout.addRow("MA短周期:", self.ma_short_spin)

            self.ma_long_spin = QSpinBox()
            self.ma_long_spin.setRange(5, 250)
            self.ma_long_spin.setValue(10)
            strategy_params_layout.addRow("MA长周期:", self.ma_long_spin)

            self.macd_short_spin = QSpinBox()
            self.macd_short_spin.setRange(5, 50)
            self.macd_short_spin.setValue(7)
            strategy_params_layout.addRow("MACD快线:", self.macd_short_spin)

            self.macd_long_spin = QSpinBox()
            self.macd_long_spin.setRange(10, 100)
            self.macd_long_spin.setValue(26)
            strategy_params_layout.addRow("MACD慢线:", self.macd_long_spin)

            self.macd_signal_spin = QSpinBox()
            self.macd_signal_spin.setRange(2, 20)
            self.macd_signal_spin.setValue(9)
            strategy_params_layout.addRow("MACD信号:", self.macd_signal_spin)

            self.kdj_n_spin = QSpinBox()
            self.kdj_n_spin.setRange(3, 30)
            self.kdj_n_spin.setValue(9)
            strategy_params_layout.addRow("KDJ N:", self.kdj_n_spin)

            self.kdj_m1_spin = QSpinBox()
            self.kdj_m1_spin.setRange(1, 10)
            self.kdj_m1_spin.setValue(3)
            strategy_params_layout.addRow("KDJ M1:", self.kdj_m1_spin)

            self.kdj_m2_spin = QSpinBox()
            self.kdj_m2_spin.setRange(1, 10)
            self.kdj_m2_spin.setValue(3)
            strategy_params_layout.addRow("KDJ M2:", self.kdj_m2_spin)

            # 回测参数
            backtest_params_group = QGroupBox("回测参数")
            backtest_params_layout = QFormLayout(backtest_params_group)

            self.initial_cash_spin = QDoubleSpinBox()
            self.initial_cash_spin.setRange(1000, 100000000)
            self.initial_cash_spin.setValue(100000.0)
            self.initial_cash_spin.setPrefix("¥")
            backtest_params_layout.addRow("初始资金:", self.initial_cash_spin)

            self.commission_spin = QDoubleSpinBox()
            self.commission_spin.setRange(0.0, 0.1)
            self.commission_spin.setSingleStep(0.0001)
            self.commission_spin.setDecimals(6)
            self.commission_spin.setValue(0.00025)  # CostModel 万2.5
            backtest_params_layout.addRow("佣金率:", self.commission_spin)

            self.slippage_spin = QDoubleSpinBox()
            self.slippage_spin.setRange(0.0, 0.1)
            self.slippage_spin.setSingleStep(0.0001)
            self.slippage_spin.setDecimals(6)
            self.slippage_spin.setValue(0.001)  # CostModel 滑点 0.1%
            backtest_params_layout.addRow("滑点:", self.slippage_spin)

            layout.addWidget(strategy_params_group)
            layout.addWidget(backtest_params_group)

            # 填充 param_controls 字典
            self.param_controls = {
                'ma_short': self.ma_short_spin,
                'ma_long': self.ma_long_spin,
                'macd_short': self.macd_short_spin,
                'macd_long': self.macd_long_spin,
                'macd_signal': self.macd_signal_spin,
                'kdj_n': self.kdj_n_spin,
                'kdj_m1': self.kdj_m1_spin,
                'kdj_m2': self.kdj_m2_spin,
                'initial_cash': self.initial_cash_spin,
                'commission_rate': self.commission_spin,
                'slippage': self.slippage_spin,
            }

            # 新增：创建绩效指标表格并放入滚动区
            self.performance_table = QTableWidget()
            self.performance_table.setColumnCount(2)
            self.performance_table.setHorizontalHeaderLabels(["绩效指标", "数值"])
            perf_scroll = QScrollArea()
            perf_scroll.setWidgetResizable(True)
            perf_scroll.setWidget(self.performance_table)
            layout.addWidget(perf_scroll)

            # 新增：创建风险指标表格并放入滚动区
            self.risk_table = QTableWidget()
            self.risk_table.setColumnCount(2)
            self.risk_table.setHorizontalHeaderLabels(["风险指标", "数值"])
            risk_scroll = QScrollArea()
            risk_scroll.setWidgetResizable(True)
            risk_scroll.setWidget(self.risk_table)
            layout.addWidget(risk_scroll)

            # 新增：创建信号明细表格
            self.signal_table = QTableWidget()
            self.signal_table.setColumnCount(5)
            self.signal_table.setHorizontalHeaderLabels(
                ["时间", "类型", "信号", "价格", "强度"])
            layout.addWidget(self.signal_table)

            # 创建持仓信息表格
            self.position_table = QTableWidget()
            self.position_table.setColumnCount(6)
            self.position_table.setHorizontalHeaderLabels([
                "股票代码", "股票名称", "持仓数量", "持仓成本", "当前价格", "盈亏比例"
            ])
            layout.addWidget(self.position_table)

            # 创建交易记录表格
            self.trade_table = QTableWidget()
            self.trade_table.setColumnCount(7)
            self.trade_table.setHorizontalHeaderLabels([
                "时间", "股票代码", "交易类型", "成交价格", "成交数量", "成交金额", "手续费"
            ])
            layout.addWidget(self.trade_table)

            logger.info("交易控件UI初始化完成")

        except Exception as e:
            error_msg = f"初始化UI失败: {str(e)}"
            logger.error(error_msg)
            logger.error(traceback.format_exc())
            self.error_occurred.emit(error_msg)

    def connect_signals(self):
        """连接信号"""
        try:
            # 连接策略选择信号
            self.strategy_combo.currentTextChanged.connect(
                self.on_strategy_changed)
            self.signal_btn.clicked.connect(self.calculate_signals)
            self.backtest_btn.clicked.connect(self.run_backtest)

            logger.info("信号连接完成")

        except Exception as e:
            error_msg = f"连接信号失败: {str(e)}"
            logger.error(error_msg)
            logger.error(traceback.format_exc())
            self.error_occurred.emit(error_msg)

    def execute_buy(self):
        """执行买入操作"""
        try:
            if not self.current_stock:
                QMessageBox.warning(self, "买入失败", "请先选择股票")
                return

            # 获取当前价格
            current_price = self._get_current_price()
            if not current_price:
                QMessageBox.warning(self, "买入失败", self._no_fresh_price_text("买入"))
                return

            # 创建买入对话框
            buy_dialog = QDialog(self)
            buy_dialog.setWindowTitle("买入股票")
            buy_dialog.setModal(True)
            buy_dialog.resize(300, 200)

            layout = QVBoxLayout(buy_dialog)

            # 股票信息
            info_label = QLabel(f"股票代码: {self.current_stock}")
            layout.addWidget(info_label)

            price_label = QLabel(f"当前价格: {current_price:.2f}")
            layout.addWidget(price_label)

            # 买入数量
            quantity_layout = QHBoxLayout()
            quantity_layout.addWidget(QLabel("买入数量:"))
            quantity_spin = QSpinBox()
            quantity_spin.setRange(100, 999999)
            quantity_spin.setValue(100)
            quantity_spin.setSingleStep(100)
            quantity_layout.addWidget(quantity_spin)
            layout.addLayout(quantity_layout)

            # 预计金额
            amount_label = QLabel(f"预计金额: {current_price * 100:.2f}")
            layout.addWidget(amount_label)

            # 更新金额显示
            def update_amount():
                amount = current_price * quantity_spin.value()
                amount_label.setText(f"预计金额: {amount:.2f}")

            quantity_spin.valueChanged.connect(update_amount)

            # 按钮
            button_layout = QHBoxLayout()
            confirm_btn = QPushButton("确认买入")
            cancel_btn = QPushButton("取消")
            button_layout.addWidget(confirm_btn)
            button_layout.addWidget(cancel_btn)
            layout.addLayout(button_layout)

            def on_confirm():
                quantity = quantity_spin.value()
                amount = current_price * quantity

                from core.services.trading_service import TradingOrder, OrderType, OrderSide
                from decimal import Decimal

                order = TradingOrder(
                    order_id=f"order_{datetime.now().strftime('%Y%m%d%H%M%S%f')}",
                    symbol=self.current_stock,
                    symbol_name=self.current_stock,
                    order_type=OrderType.MARKET,
                    side=OrderSide.BUY,
                    quantity=quantity,
                    price=Decimal(str(current_price))
                )

                if self._trading_confirmation_service:
                    try:
                        _approved, _msg = self._trading_confirmation_service.confirm_order(order)

                        if _approved is not True:
                            error_msg = _msg or '订单验证失败'
                            QMessageBox.warning(self, "买入失败", f"订单验证失败: {error_msg}")
                            return
                    except Exception as e:
                        logger.error(f"订单验证异常: {e}")
                        show_user_error(self, "买入失败", e, context='订单验证异常:', level='warning')
                        return

                if self._trading_service:
                    try:
                        success, result = self._trading_service.create_order(
                            symbol=self.current_stock,
                            symbol_name=self.current_stock,
                            order_type=OrderType.MARKET,
                            side=OrderSide.BUY,
                            quantity=quantity,
                            price=Decimal(str(current_price))
                        )
                        if not success:
                            QMessageBox.warning(self, "买入失败", f"创建订单失败: {result}")
                            return
                        order_id = result

                        success, message = self._trading_service.execute_order(
                            order_id, Decimal(str(current_price))
                        )
                        if not success:
                            QMessageBox.warning(self, "买入失败", f"执行订单失败: {message}")
                            return
                    except Exception as e:
                        logger.error(f"交易服务调用异常: {e}")
                        show_user_error(self, "买入失败", e, context='交易服务异常:', level='warning')
                        return
                else:
                    logger.warning("TradingService 不可用，仅记录本地交易"); _local_only=True

                trade_record = {
                    'time': datetime.now(),
                    'stock_code': self.current_stock,
                    'type': 'BUY',
                    'price': current_price,
                    'quantity': quantity,
                    'amount': amount,
                    'fee': _trade_fee(amount, is_sell=False), 'local_only': True,
                    'execution_mode': 'local', 'broker_filled': False, 'status': 'local_recorded'
                }

                self._update_position(trade_record)
                self._record_trade(trade_record)
                self.trade_executed.emit(trade_record)

                QMessageBox.information(self, "本地记账（未真实下单）",
                                        f"{'交易服务不可用，仅本地记录，未真实下单：' if locals().get('_local_only', False) else '本地组合记账完成，未接入真实券商，未真实下单：'}{self.current_stock} {quantity}股")
                buy_dialog.accept()

            confirm_btn.clicked.connect(on_confirm)
            cancel_btn.clicked.connect(buy_dialog.reject)

            buy_dialog.exec_()

        except Exception as e:
            error_msg = f"买入操作失败: {str(e)}"
            logger.error(error_msg)
            logger.error(traceback.format_exc())
            self.error_occurred.emit(error_msg)

    def execute_sell(self):
        """执行卖出操作"""
        try:
            if not self.current_stock:
                QMessageBox.warning(self, "卖出失败", "请先选择股票")
                return

            # 检查持仓
            position = self._get_position(self.current_stock)
            if not position or position['quantity'] <= 0:
                QMessageBox.warning(self, "卖出失败", "没有该股票的持仓")
                return

            # 获取当前价格
            current_price = self._get_current_price()
            if not current_price:
                QMessageBox.warning(self, "卖出失败", self._no_fresh_price_text("卖出"))
                return

            # 创建卖出对话框
            sell_dialog = QDialog(self)
            sell_dialog.setWindowTitle("卖出股票")
            sell_dialog.setModal(True)
            sell_dialog.resize(300, 250)

            layout = QVBoxLayout(sell_dialog)

            # 股票信息
            info_label = QLabel(f"股票代码: {self.current_stock}")
            layout.addWidget(info_label)

            price_label = QLabel(f"当前价格: {current_price:.2f}")
            layout.addWidget(price_label)

            # 持仓信息
            position_label = QLabel(f"持仓数量: {position['quantity']}")
            layout.addWidget(position_label)

            cost_label = QLabel(f"持仓成本: {position['cost']:.2f}")
            layout.addWidget(cost_label)

            # 卖出数量
            quantity_layout = QHBoxLayout()
            quantity_layout.addWidget(QLabel("卖出数量:"))
            quantity_spin = QSpinBox()
            sell_min_qty = min(100, position['quantity'])
            quantity_spin.setRange(sell_min_qty, position['quantity'])
            quantity_spin.setValue(sell_min_qty)
            quantity_spin.setSingleStep(100)
            quantity_layout.addWidget(quantity_spin)
            layout.addLayout(quantity_layout)

            # 预计金额和盈亏
            amount_label = QLabel(
                f"预计金额: {current_price * quantity_spin.value():.2f}")
            layout.addWidget(amount_label)

            profit_label = QLabel()
            layout.addWidget(profit_label)

            # 更新金额和盈亏显示
            def update_amount():
                quantity = quantity_spin.value()
                amount = current_price * quantity
                cost_amount = position['cost'] * quantity
                profit = amount - cost_amount
                profit_rate = (profit / cost_amount) * \
                    100 if cost_amount > 0 else 0

                amount_label.setText(f"预计金额: {amount:.2f}")
                profit_label.setText(
                    f"预计盈亏: {profit:.2f} ({profit_rate:.2f}%)")

                # 设置盈亏颜色
                if profit > 0:
                    profit_label.setStyleSheet("color: red;")
                elif profit < 0:
                    profit_label.setStyleSheet("color: green;")
                else:
                    profit_label.setStyleSheet("color: black;")

            quantity_spin.valueChanged.connect(update_amount)
            update_amount()  # 初始化显示

            # 按钮
            button_layout = QHBoxLayout()
            confirm_btn = QPushButton("确认卖出")
            cancel_btn = QPushButton("取消")
            button_layout.addWidget(confirm_btn)
            button_layout.addWidget(cancel_btn)
            layout.addLayout(button_layout)

            def on_confirm():
                quantity = quantity_spin.value()
                amount = current_price * quantity

                from core.services.trading_service import TradingOrder, OrderType, OrderSide
                from decimal import Decimal

                order = TradingOrder(
                    order_id=f"order_{datetime.now().strftime('%Y%m%d%H%M%S%f')}",
                    symbol=self.current_stock,
                    symbol_name=self.current_stock,
                    order_type=OrderType.MARKET,
                    side=OrderSide.SELL,
                    quantity=quantity,
                    price=Decimal(str(current_price))
                )

                if self._trading_confirmation_service:
                    try:
                        _approved, _msg = self._trading_confirmation_service.confirm_order(order)

                        if _approved is not True:
                            error_msg = _msg or '订单验证失败'
                            QMessageBox.warning(self, "卖出失败", f"订单验证失败: {error_msg}")
                            return
                    except Exception as e:
                        logger.error(f"订单验证异常: {e}")
                        show_user_error(self, "卖出失败", e, context='订单验证异常:', level='warning')
                        return

                if self._trading_service:
                    try:
                        success, result = self._trading_service.create_order(
                            symbol=self.current_stock,
                            symbol_name=self.current_stock,
                            order_type=OrderType.MARKET,
                            side=OrderSide.SELL,
                            quantity=quantity,
                            price=Decimal(str(current_price))
                        )
                        if not success:
                            QMessageBox.warning(self, "卖出失败", f"创建订单失败: {result}")
                            return
                        order_id = result

                        success, message = self._trading_service.execute_order(
                            order_id, Decimal(str(current_price))
                        )
                        if not success:
                            QMessageBox.warning(self, "卖出失败", f"执行订单失败: {message}")
                            return
                    except Exception as e:
                        logger.error(f"交易服务调用异常: {e}")
                        show_user_error(self, "卖出失败", e, context='交易服务异常:', level='warning')
                        return
                else:
                    logger.warning("TradingService 不可用，仅记录本地交易"); _local_only=True

                trade_record = {
                    'time': datetime.now(),
                    'stock_code': self.current_stock,
                    'type': 'SELL',
                    'price': current_price,
                    'quantity': quantity,
                    'amount': amount,
                    'fee': _trade_fee(amount, is_sell=True), 'local_only': True,
                    'execution_mode': 'local', 'broker_filled': False, 'status': 'local_recorded'
                }

                self._update_position(trade_record)
                self._record_trade(trade_record)

                # 发送信号
                self.trade_executed.emit(trade_record)

                QMessageBox.information(self, "本地记账（未真实下单）",
                                        f"{'交易服务不可用，仅本地记录，未真实下单：' if locals().get('_local_only', False) else '本地组合记账完成，未接入真实券商，未真实下单：'}{self.current_stock} {quantity}股")
                sell_dialog.accept()

            confirm_btn.clicked.connect(on_confirm)
            cancel_btn.clicked.connect(sell_dialog.reject)

            sell_dialog.exec_()

        except Exception as e:
            error_msg = f"卖出操作失败: {str(e)}"
            logger.error(error_msg)
            logger.error(traceback.format_exc())
            self.error_occurred.emit(error_msg)

    def cancel_order(self):
        """撤销订单"""
        try:
            # 获取待撤销的订单列表
            pending_orders = self._get_pending_orders()

            if pending_orders is None:
                QMessageBox.warning(self, "撤单", "待撤销订单查询失败/服务不可用,状态未知")
                return
            if not pending_orders:
                QMessageBox.information(self, "撤单", "没有待撤销的订单")
                return

            # 创建撤单对话框
            cancel_dialog = QDialog(self)
            cancel_dialog.setWindowTitle("撤销订单")
            cancel_dialog.setModal(True)
            cancel_dialog.resize(400, 300)

            layout = QVBoxLayout(cancel_dialog)

            # 订单列表
            order_table = QTableWidget()
            order_table.setColumnCount(5)
            order_table.setHorizontalHeaderLabels(
                ["订单ID", "股票代码", "类型", "价格", "数量"])
            order_table.setRowCount(len(pending_orders))

            for i, order in enumerate(pending_orders):
                order_table.setItem(i, 0, QTableWidgetItem(str(order['id'])))
                order_table.setItem(
                    i, 1, QTableWidgetItem(order['stock_code']))
                order_table.setItem(i, 2, QTableWidgetItem(order['type']))
                order_table.setItem(
                    i, 3, QTableWidgetItem(f"{order['price']:.2f}"))
                order_table.setItem(
                    i, 4, QTableWidgetItem(str(order['quantity'])))

            order_table.resizeColumnsToContents()
            layout.addWidget(order_table)

            # 按钮
            button_layout = QHBoxLayout()
            cancel_btn = QPushButton("撤销选中订单")
            cancel_all_btn = QPushButton("撤销全部订单")
            close_btn = QPushButton("关闭")
            button_layout.addWidget(cancel_btn)
            button_layout.addWidget(cancel_all_btn)
            button_layout.addWidget(close_btn)
            layout.addLayout(button_layout)

            def cancel_selected():
                current_row = order_table.currentRow()
                if current_row >= 0:
                    order = pending_orders[current_row]
                    try:
                        self._cancel_order(order['id'])
                        QMessageBox.information(
                            self, "撤单成功", f"订单 {order['id']} 已撤销")
                        cancel_dialog.accept()
                    except Exception as e:
                        reply = QMessageBox.question(
                            self, "撤单失败",
                            f"撤销订单 {order['id']} 失败:\n{str(e)}\n\n是否重试？",
                            QMessageBox.Yes | QMessageBox.No
                        )
                        if reply == QMessageBox.Yes:
                            cancel_selected()
                else:
                    QMessageBox.warning(self, "撤单失败", "请选择要撤销的订单")

            def cancel_all():
                reply = QMessageBox.question(self, "确认撤单", "确定要撤销所有订单吗？",
                                             QMessageBox.Yes | QMessageBox.No)
                if reply == QMessageBox.Yes:
                    failed_orders = []
                    for order in pending_orders:
                        try:
                            self._cancel_order(order['id'])
                        except Exception as e:
                            failed_orders.append(order['id'])
                            logger.error(f"撤单失败 {order['id']}: {e}")
                    if failed_orders:
                        QMessageBox.warning(
                            self, "部分撤单失败",
                            f"以下订单撤单失败: {', '.join(failed_orders)}"
                        )
                    else:
                        QMessageBox.information(
                            self, "撤单成功", f"已撤销 {len(pending_orders)} 个订单")
                    cancel_dialog.accept()

            cancel_btn.clicked.connect(cancel_selected)
            cancel_all_btn.clicked.connect(cancel_all)
            close_btn.clicked.connect(cancel_dialog.reject)

            cancel_dialog.exec_()

        except Exception as e:
            error_msg = f"撤单操作失败: {str(e)}"
            logger.error(error_msg)
            logger.error(traceback.format_exc())
            self.error_occurred.emit(error_msg)

    def update_stock(self, stock_info: Dict[str, str]) -> bool:
        """更新股票信息;身份别名冲突/缺失拒绝并报错,返回是否成功。"""
        try:
            code, error = _resolve_stock_code(stock_info)
            if code is None:
                self.current_stock = None
                self.last_stock_identity_error = error
                logger.error(f"update_stock: {error}")
                QMessageBox.warning(
                    self, "股票选择错误",
                    f"update_stock：{error}，请重新选择股票！")
                return False
            self.current_stock = code
            self.last_stock_identity_error = ''

            # 清除现有数据
            self.clear_data()

            # 重新计算信号
            self.calculate_signals()
            return True

        except Exception as e:
            logger.error(f"更新股票信息失败: {str(e)}")
            return False

    def update_signals(self, signals: List[Dict[str, Any]]):
        """更新信号列表

        Args:
            signals: 信号列表
        """
        try:
            self.current_signals = signals

            self.signal_table.setRowCount(len(signals))

            for i, signal in enumerate(signals):
                self.signal_table.setItem(
                    i, 0,
                    QTableWidgetItem(signal['time'].strftime('%Y-%m-%d'))
                )
                self.signal_table.setItem(
                    i, 1,
                    QTableWidgetItem(signal['type'])
                )
                self.signal_table.setItem(
                    i, 2,
                    QTableWidgetItem(signal['signal'])
                )
                self.signal_table.setItem(
                    i, 3,
                    QTableWidgetItem(f"{signal['price']:.3f}")
                )
                self.signal_table.setItem(
                    i, 4,
                    QTableWidgetItem(f"{signal['strength']:.4f}")
                )

            # 调整列宽
            self.signal_table.resizeColumnsToContents()

        except Exception as e:
            logger.error(f"更新信号列表失败: {str(e)}")

    def update_backtest_results(self, results: Dict[str, Any]):
        """美化回测结果表格，支持多策略对比和多种可视化"""
        try:
            from PyQt5.QtWidgets import QTableWidgetItem, QAbstractItemView, QHeaderView, QPushButton, QDialog, QVBoxLayout, QLabel
            from PyQt5.QtGui import QFont, QColor, QBrush
            # 1. 分组展示绩效、风险、交易指标
            # 扁平metrics dict与{performance/metrics:{...}}两种结构都对齐展示
            if not isinstance(results, dict):
                results = {}
            perf = results.get('performance') or results.get('metrics')
            if not isinstance(perf, dict) or not perf:
                perf = {k: v for k, v in results.items()
                        if k not in ('risk', 'trades', 'error', 'performance', 'metrics')
                        and isinstance(v, (int, float)) and not isinstance(v, bool)}
            risk = results.get('risk', {})
            if not isinstance(risk, dict):
                risk = {}
            trades = results.get('trades', [])
            perf_items = list(perf.items())
            self.performance_table.setRowCount(len(perf_items))
            font_bold = QFont()
            font_bold.setBold(True)
            for i, (k, v) in enumerate(perf_items):
                item0 = QTableWidgetItem(str(k))
                item1 = QTableWidgetItem(
                    f"{v:.4f}" if isinstance(v, float) else str(v))
                if ('率' in str(k) or 'return' in str(k)) and isinstance(v, (int, float)) \
                        and not isinstance(v, bool):
                    item1.setForeground(
                        QColor('green') if v >= 0 else QColor('red'))
                if i % 2 == 0:
                    item0.setBackground(QBrush(QColor(245, 245, 250)))
                    item1.setBackground(QBrush(QColor(245, 245, 250)))
                item0.setFont(font_bold)
                item1.setFont(font_bold)
                self.performance_table.setItem(i, 0, item0)
                self.performance_table.setItem(i, 1, item1)
            self.performance_table.setSortingEnabled(True)
            self.performance_table.setSelectionBehavior(
                QAbstractItemView.SelectRows)
            self.performance_table.setEditTriggers(
                QAbstractItemView.NoEditTriggers)
            self.performance_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
            self.performance_table.setStyleSheet(
                "QTableWidget {border-radius: 8px; border: 1px solid #d0d0d0; background: #fff;}")
            risk_items = list(risk.items())
            self.risk_table.setRowCount(len(risk_items))
            for i, (k, v) in enumerate(risk_items):
                item0 = QTableWidgetItem(str(k))
                item1 = QTableWidgetItem(
                    f"{v:.4f}" if isinstance(v, float) else str(v))
                if 'drawdown' in k or '风险' in k:
                    item1.setForeground(QColor('red'))
                if i % 2 == 0:
                    item0.setBackground(QBrush(QColor(245, 245, 250)))
                    item1.setBackground(QBrush(QColor(245, 245, 250)))
                item0.setFont(font_bold)
                item1.setFont(font_bold)
                self.risk_table.setItem(i, 0, item0)
                self.risk_table.setItem(i, 1, item1)
            self.risk_table.setSortingEnabled(True)
            self.risk_table.setSelectionBehavior(QAbstractItemView.SelectRows)
            self.risk_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
            self.risk_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
            self.risk_table.setStyleSheet(
                "QTableWidget {border-radius: 8px; border: 1px solid #d0d0d0; background: #fff;}")
            # 2. 多策略对比与自定义可视化
            if hasattr(self, 'trend_chart_area'):
                self.trend_chart_area.setHtml("")
            else:
                self.trend_chart_area = QWebEngineView()
                self.layout().addWidget(self.trend_chart_area)
            # 多策略对比数据结构：results['multi_strategy'] = {'策略A': {...}, '策略B': {...}}
            multi_strategy = results.get('multi_strategy', None)
            fig = go.Figure()
            if multi_strategy:
                # 分组柱状图：对比年化收益、最大回撤等
                metrics = ['annualized_return', 'max_drawdown', 'sharpe_ratio']
                data = {k: [v.get(m, 0) for m in metrics]
                        for k, v in multi_strategy.items()}
                for i, m in enumerate(metrics):
                    fig.add_trace(go.Bar(name=m, x=list(data.keys()), y=[
                                  v[i] for v in data.values()]))
                fig.update_layout(
                    barmode='group', title='多策略分组对比', template='plotly_white')
                # 热力图
                heat_data = pd.DataFrame(data, index=metrics)
                fig2 = go.Figure(data=go.Heatmap(
                    z=heat_data.values, x=heat_data.columns, y=heat_data.index, colorscale='Viridis'))
                fig2.update_layout(title='多策略指标热力图', template='plotly_white')
                # 雷达图
                for k, v in data.items():
                    fig3 = go.Figure()
                    fig3.add_trace(go.Scatterpolar(
                        r=v, theta=metrics, fill='toself', name=k))
                    fig3.update_layout(polar=dict(radialaxis=dict(
                        visible=True)), showlegend=True, title=f'{k}雷达图', template='plotly_white')
                    # 合并雷达图到主图
                    html3 = pio.to_html(
                        fig3, full_html=False, include_plotlyjs='cdn')
                    self.trend_chart_area.setHtml(
                        self.trend_chart_area.page().toHtml() + html3)
                # 主分组图和热力图合并
                html = pio.to_html(fig, full_html=False,
                                   include_plotlyjs='cdn')
                html2 = pio.to_html(fig2, full_html=False,
                                    include_plotlyjs=False)
                self.trend_chart_area.setHtml(html + html2)
            else:
                # 单策略：趋势、回撤、收益分布
                equity = results.get('equity_curve')
                drawdown = results.get('drawdown_curve')
                returns = results.get('returns_histogram')
                if equity is not None:
                    fig.add_trace(go.Scatter(y=equity, mode='lines',
                                  name='资金曲线', line=dict(color='blue')))
                if drawdown is not None:
                    fig.add_trace(go.Scatter(y=drawdown, mode='lines',
                                  name='回撤曲线', line=dict(color='red')))
                if returns is not None:
                    fig.add_trace(
                        go.Bar(y=returns, name='收益分布', marker_color='orange'))
                fig.update_layout(title='回测结果可视化', template='plotly_white')
                html = pio.to_html(fig, full_html=False,
                                   include_plotlyjs='cdn')
                self.trend_chart_area.setHtml(html)
            # 3. 新增详细结果弹窗按钮
            if not hasattr(self, 'detail_btn'):
                self.detail_btn = QPushButton('详细结果')
                self.layout().addWidget(self.detail_btn)
                self.detail_btn.clicked.connect(
                    lambda: self.show_detail_dialog(results))
        except Exception as e:
            if True:  # 使用Loguru日志
                logger.error(f"回测结果展示美化/多策略对比失败: {str(e)}")

    def show_detail_dialog(self, results: dict):
        """弹出详细结果对话框，整合所有分组表格和图表，主UI可并行操作"""
        from PyQt5.QtWidgets import QDialog, QVBoxLayout, QLabel, QTableWidget, QTableWidgetItem, QHeaderView, QPushButton
        dialog = QDialog(self)
        dialog.setWindowTitle("回测详细结果")
        layout = QVBoxLayout(dialog)
        # 绩效
        perf = results.get('performance') or results.get('metrics') or {}
        perf_table = QTableWidget()
        perf_table.setColumnCount(2)
        perf_table.setHorizontalHeaderLabels(["绩效指标", "数值"])
        perf_items = list(perf.items())
        perf_table.setRowCount(len(perf_items))
        for i, (k, v) in enumerate(perf_items):
            perf_table.setItem(i, 0, QTableWidgetItem(str(k)))
            perf_table.setItem(i, 1, QTableWidgetItem(
                f"{v:.4f}" if isinstance(v, float) else str(v)))
        perf_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        layout.addWidget(QLabel("绩效指标："))
        layout.addWidget(perf_table)
        risk = results.get('risk', {})
        risk_table = QTableWidget()
        risk_table.setColumnCount(2)
        risk_table.setHorizontalHeaderLabels(["风险指标", "数值"])
        risk_items = list(risk.items())
        risk_table.setRowCount(len(risk_items))
        for i, (k, v) in enumerate(risk_items):
            risk_table.setItem(i, 0, QTableWidgetItem(str(k)))
            risk_table.setItem(i, 1, QTableWidgetItem(
                f"{v:.4f}" if isinstance(v, float) else str(v)))
        risk_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        layout.addWidget(QLabel("风险指标："))
        layout.addWidget(risk_table)
        trades = results.get('trades', [])
        if trades:
            trades_table = QTableWidget()
            trades_table.setColumnCount(len(trades[0]))
            trades_table.setHorizontalHeaderLabels(list(trades[0].keys()))
            trades_table.setRowCount(len(trades))
            for i, trade in enumerate(trades):
                for col, k in enumerate(trade.keys()):
                    trades_table.setItem(
                        i, col, QTableWidgetItem(str(trade[k])))
            trades_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
            layout.addWidget(QLabel("交易明细："))
            layout.addWidget(trades_table)
        # 可视化图表
        equity = results.get('equity_curve')
        drawdown = results.get('drawdown_curve')
        returns = results.get('returns_histogram')
        fig = go.Figure()
        if equity is not None:
            fig.add_trace(go.Scatter(y=equity, mode='lines',
                          name='资金曲线', line=dict(color='blue')))
        if drawdown is not None:
            fig.add_trace(go.Scatter(y=drawdown, mode='lines',
                          name='回撤曲线', line=dict(color='red')))
        if returns is not None:
            fig.add_trace(
                go.Bar(y=returns, name='收益分布', marker_color='orange'))
        fig.update_layout(title='回测结果可视化', template='plotly_white')
        chart = QWebEngineView()
        html = pio.to_html(fig, full_html=False, include_plotlyjs='cdn')
        chart.setHtml(html)
        layout.addWidget(QLabel("可视化图表："))
        layout.addWidget(chart)
        # 导出按钮
        export_btn = QPushButton('导出结果')
        layout.addWidget(export_btn)

        def export():
            from PyQt5.QtWidgets import QFileDialog
            file, _ = QFileDialog.getSaveFileName(
                dialog, "导出回测结果", "backtest_results.xlsx", "Excel Files (*.xlsx)")
            if file:
                with pd.ExcelWriter(file) as writer:
                    pd.DataFrame(perf.items(), columns=["绩效指标", "数值"]).to_excel(
                        writer, sheet_name="绩效", index=False)
                    pd.DataFrame(risk.items(), columns=["风险指标", "数值"]).to_excel(
                        writer, sheet_name="风险", index=False)
                    if trades:
                        pd.DataFrame(trades).to_excel(
                            writer, sheet_name="交易明细", index=False)
        export_btn.clicked.connect(export)
        dialog.setLayout(layout)
        dialog.resize(900, 700)
        dialog.exec_()

    def export_backtest_results(self):
        """一键导出全部回测结果（绩效、风险、交易、持仓、图表）"""
        try:
            file_path, _ = QFileDialog.getSaveFileName(
                self, "导出回测结果", "回测结果", "Excel Files (*.xlsx);;CSV Files (*.csv)")
            if not file_path:
                return
            # 导出绩效、风险、交易、持仓
            perf_data = [[self.performance_table.item(i, 0).text(), self.performance_table.item(i, 1).text()]
                         for i in range(self.performance_table.rowCount())]
            risk_data = [[self.risk_table.item(i, 0).text(), self.risk_table.item(
                i, 1).text()] for i in range(self.risk_table.rowCount())]
            trade_data = [[self.trade_table.item(i, j).text() for j in range(self.trade_table.columnCount())]
                          for i in range(self.trade_table.rowCount())]
            pos_data = [[self.position_table.item(i, j).text() for j in range(self.position_table.columnCount())]
                        for i in range(self.position_table.rowCount())]
            if file_path.lower().endswith('.csv'):
                frames = []
                for sheet, data, cols in [
                        ("绩效指标", perf_data, ["指标", "数值"]),
                        ("风险指标", risk_data, ["风险指标", "数值"]),
                        ("交易明细", trade_data, None),
                        ("持仓明细", pos_data, None)]:
                    frame = pd.DataFrame(data, columns=cols)
                    frame.insert(0, "表", sheet)
                    frames.append(frame)
                pd.concat(frames, ignore_index=True).to_csv(
                    file_path, index=False, encoding='utf-8-sig')
            else:
                if not file_path.lower().endswith('.xlsx'):
                    file_path += '.xlsx'
                with pd.ExcelWriter(file_path) as writer:
                    pd.DataFrame(perf_data, columns=["指标", "数值"]).to_excel(
                        writer, sheet_name="绩效指标", index=False)
                    pd.DataFrame(risk_data, columns=["风险指标", "数值"]).to_excel(
                        writer, sheet_name="风险指标", index=False)
                    pd.DataFrame(trade_data).to_excel(
                        writer, sheet_name="交易明细", index=False)
                    pd.DataFrame(pos_data).to_excel(
                        writer, sheet_name="持仓明细", index=False)
            QMessageBox.information(self, "导出成功", "回测结果已导出")
        except Exception as e:
            show_user_error(self, "导出失败", e, context='导出回测结果失败:', level='critical')

    def clear_data(self):
        """清除数据"""
        try:
            self.signal_table.setRowCount(0)
            self.performance_table.setRowCount(0)
            self.risk_table.setRowCount(0)
            self.trade_table.setRowCount(0)
            self.position_table.setRowCount(0)

            self.current_signals = []
            self.current_positions = []

        except Exception as e:
            logger.error(f"清除数据失败: {str(e)}")

    def _run_analysis_async(self, button, analysis_func, *args, progress_callback=None, **kwargs):
        original_text = button.text()
        button.setText("取消")
        button._interrupted = False
        # 代次号:取消后新启动一轮时,旧轮on_done不得冲掉新轮连接
        gen = getattr(button, '_run_gen', 0) + 1
        button._run_gen = gen
        state = {'future': None}

        def on_cancel():
            button._interrupted = True
            button._run_gen = gen + 1  # 使本轮on_done失效
            fut = state.get('future')
            if fut is not None:
                fut.cancel()  # 未启动可真取消;运行中靠_interrupted协作检查
            button.setText(original_text)
            button.setEnabled(True)
            try:
                button.clicked.disconnect()
            except Exception:
                pass
            button.clicked.connect(lambda: self._run_analysis_async(
                button, analysis_func, *args, progress_callback=progress_callback, **kwargs))
        try:
            button.clicked.disconnect()
        except Exception:
            pass
        button.clicked.connect(on_cancel)

        def task():
            if getattr(button, '_interrupted', False):
                return {'error': '已取消'}
            # impl不接受progress_callback时不透传,防潜伏TypeError
            import inspect as _ins
            if progress_callback is not None and 'progress_callback' in _ins.signature(analysis_func).parameters:
                return analysis_func(*args, progress_callback=progress_callback, **kwargs)
            return analysis_func(*args, **kwargs)

        def on_done(future):
            if getattr(button, '_run_gen', gen) != gen:
                return  # 已取消/新轮已启动,旧结果不更新UI
            # R6: surface worker failure instead of fake completion.
            try:
                result = future.result()
                if isinstance(result, dict) and result.get('error'):
                    QMessageBox.warning(self, "分析未完成", str(result['error']))
            except Exception as e:
                logger.error(f"分析异常: {e}")
                from core.utils.user_error import show_user_error
                show_user_error(self, "分析失败", e, context='分析失败:', level='warning')
            button.setText(original_text)
            button.setEnabled(True)
            try:
                button.clicked.disconnect()
            except Exception:
                pass
            button.clicked.connect(lambda: self._run_analysis_async(
                button, analysis_func, *args, progress_callback=progress_callback, **kwargs))
            if progress_callback:
                progress_callback(1, 1)
        import os
        from concurrent.futures import ThreadPoolExecutor
        if not hasattr(self, '_thread_pool'):
            self._thread_pool = ThreadPoolExecutor(os.cpu_count() * 2)
        future = self._thread_pool.submit(task)
        state['future'] = future
        _poll = QTimer(self); _poll.setInterval(100)
        def _check():
            if future.done(): _poll.stop(); on_done(future)
        _poll.timeout.connect(_check); _poll.start()
        # 支持进度回调
        if progress_callback:
            progress_callback(0, 1)  # 起始0,完成时on_done回调(1,1)

    def calculate_signals(self):
        self._run_analysis_async(self.signal_btn, self._calculate_signals_impl)

    def _calculate_signals_impl(self):
        """计算交易信号的实际实现"""
        try:
            strategy_name = self.strategy_combo.currentText()
            _supported = {"MA策略", "均线策略", "MACD策略", "RSI策略",
                          "布林带策略", "KDJ策略"}
            if strategy_name not in _supported:
                _msg = f"策略未实现/不支持: {strategy_name or '(空)'}"
                logger.error(_msg)
                QTimer.singleShot(0, self, lambda m=_msg: QMessageBox.warning(self, "提示", m))
                return {"error": _msg}
            # 策略名统一:下拉MA策略与内部均线策略同一策略
            strategy_name = "MA策略" if strategy_name == "均线策略" else strategy_name

            logger.info(f"开始计算信号，策略: {strategy_name}")

            # 使用交易服务计算信号
            if self._trading_service and hasattr(self._trading_service, 'calculate_signals'):
                signals = self._trading_service.calculate_signals(
                    stock_code=self.current_stock.strip(),
                    kdata=self._kdata_cache.get(self.current_stock.strip()) if hasattr(self, '_kdata_cache') else None,
                    strategy=strategy_name
                )
            else:
                return {"error": "交易服务不可用,信号未生成"}

            if signals is None or (isinstance(signals, dict) and signals.get('error')):
                _err = signals.get('error') if isinstance(signals, dict) else f"策略 {strategy_name} 未能生成信号。"
                logger.error(str(_err))
                return {"error": str(_err)}
            if isinstance(signals, dict) and 'signals' in signals:
                signals = signals['signals']
            if not isinstance(signals, (list, tuple)):
                return {"error": f"策略 {strategy_name} 信号形态非法: {type(signals).__name__}"}
            signals = list(signals)

            logger.info(f"成功计算 {len(signals)} 个信号")

            # 更新UI —— 通过QTimer.singleShot调度回主线程执行
            QTimer.singleShot(0, self, lambda s=signals: self.update_signals(s))

            return {"signals": signals, "empty": len(signals) == 0}
        except Exception as e:
            error_msg = f"计算信号时出错: {e}"
            logger.error(error_msg, exc_info=True)
            return {"error": error_msg}

    def run_backtest(self):
        self._run_analysis_async(self.backtest_btn, self._run_backtest_impl)

    def reset_params(self):
        """重置参数"""
        try:
            # 重置策略参数
            self.ma_short_spin.setValue(5)
            self.ma_long_spin.setValue(10)
            self.macd_short_spin.setValue(7)
            self.macd_long_spin.setValue(26)
            self.macd_signal_spin.setValue(9)
            self.kdj_n_spin.setValue(9)
            self.kdj_m1_spin.setValue(3)
            self.kdj_m2_spin.setValue(3)

            # 重置回测参数
            self.initial_cash_spin.setValue(100000.0)
            self.commission_spin.setValue(0.00025)  # CostModel 万2.5
            self.slippage_spin.setValue(0.001)  # CostModel 滑点 0.1%

        except Exception as e:
            logger.info(f"重置参数失败: {str(e)}")

    def on_strategy_changed(self, strategy: str):
        """处理策略变更事件，仅切换参数区，不自动回测"""
        try:
            self.strategy_changed.emit(strategy)
            # 只刷新参数区，不自动回测
            self.update_parameters_visibility()
        except Exception as e:
            logger.error(f"处理策略变更失败: {str(e)}")

    def update_parameters_visibility(self):
        """根据当前选择的策略显示/隐藏对应的参数控件"""
        strategy_name = self.strategy_combo.currentText() if hasattr(self, 'strategy_combo') else ""

        if hasattr(self, 'ma_short_spin'):
            self.ma_short_spin.setVisible(strategy_name == "MA策略")
        if hasattr(self, 'ma_long_spin'):
            self.ma_long_spin.setVisible(strategy_name == "MA策略")

        if hasattr(self, 'macd_short_spin'):
            self.macd_short_spin.setVisible(strategy_name == "MACD策略")
        if hasattr(self, 'macd_long_spin'):
            self.macd_long_spin.setVisible(strategy_name == "MACD策略")
        if hasattr(self, 'macd_signal_spin'):
            self.macd_signal_spin.setVisible(strategy_name == "MACD策略")

        if hasattr(self, 'kdj_n_spin'):
            self.kdj_n_spin.setVisible(strategy_name == "KDJ策略")
        if hasattr(self, 'kdj_m1_spin'):
            self.kdj_m1_spin.setVisible(strategy_name == "KDJ策略")
        if hasattr(self, 'kdj_m2_spin'):
            self.kdj_m2_spin.setVisible(strategy_name == "KDJ策略")

    def refresh(self) -> None:
        """
        刷新交易控件内容，异常只记录日志不抛出。
        """
        try:
            self.clear_data()
            self.calculate_signals()
        except Exception as e:
            error_msg = f"刷新交易控件失败: {str(e)}"
            logger.error(error_msg)
            logger.error(traceback.format_exc())
            # 发射异常信号，主窗口可捕获弹窗
            self.error_occurred.emit(error_msg)

    def update(self) -> None:
        """
        兼容旧接口，重定向到refresh。
        """
        self.refresh()

    def reload(self) -> None:
        """
        兼容旧接口，重定向到refresh。
        """
        self.refresh()

    def _run_backtest_impl(self):
        """统一回测实现，支持所有策略，参数标准化，结果自动刷新到UI"""
        try:
            if not self.current_stock or not isinstance(self.current_stock, str) or not self.current_stock.strip():
                logger.warning("请先选择股票")
                QTimer.singleShot(0, self, lambda: QMessageBox.warning(self, "回测错误", "未选择有效的股票代码，请先选择股票！"))
                return False
            strategy = self.strategy_combo.currentText()
            params = {}
            for k, v in self.param_controls.items():
                if isinstance(v, (QSpinBox, QDoubleSpinBox)):
                    params[k] = v.value()
                elif isinstance(v, QComboBox):
                    params[k] = v.currentText()
            params['strategy'] = strategy
            params['stock'] = self.current_stock.strip()
            params['start_date'] = getattr(self, 'start_date', None).date().strftime(
                '%Y-%m-%d') if hasattr(self, 'start_date') else ''
            params['end_date'] = getattr(self, 'end_date', None).date().strftime(
                '%Y-%m-%d') if hasattr(self, 'end_date') else ''
            params['initial_cash'] = self.initial_cash_spin.value() if hasattr(
                self, 'initial_cash_spin') and self.initial_cash_spin is not None else 100000.0
            params['commission_rate'] = self.commission_spin.value() if hasattr(
                self, 'commission_spin') and self.commission_spin is not None else 0.00025
            params['slippage'] = self.slippage_spin.value() if hasattr(
                self, 'slippage_spin') and self.slippage_spin is not None else 0.001
            logger.info(f"开始回测 - 策略: {strategy}")

            # 使用统一回测引擎
            from backtest.unified_backtest_engine import UnifiedBacktestEngine, BacktestLevel

            # 获取股票数据并生成信号（TET模式优先）
            from core.containers import get_service_container
            from core.services import StockService, AssetService
            from core.plugin_types import AssetType

            # 通过服务容器获取服务
            service_container = get_service_container()
            kdata = None

            #  优先尝试AssetService（TET模式）
            try:
                asset_service = service_container.resolve(AssetService)
                if asset_service:
                    logger.info(f" TradingWidget使用TET模式获取数据: {self.current_stock.strip()}")
                    kdata = asset_service.get_historical_data(
                        symbol=self.current_stock.strip(),
                        asset_type=AssetType.STOCK_A,
                        period='D'
                    )
                    if kdata is not None and not kdata.empty:
                        logger.info(f" TET模式获取成功: {self.current_stock.strip()} | 记录数: {len(kdata)}")
                    else:
                        logger.warning(f" TET模式返回空数据: {self.current_stock.strip()}")
                        kdata = None
            except Exception as e:
                logger.warning(f" TET模式获取失败: {e}")
                kdata = None

            #  降级到StockService
            if kdata is None or (hasattr(kdata, 'empty') and kdata.empty):
                stock_service = service_container.get_service(StockService)
                if stock_service:
                    logger.info(f" 降级到StockService模式: {self.current_stock.strip()}")
                    kdata = stock_service.get_kdata(self.current_stock.strip())
                    if kdata is not None and not kdata.empty:
                        logger.info(f" StockService获取成功: {self.current_stock.strip()} | 记录数: {len(kdata)}")

            if kdata is None or kdata.empty:
                raise ValueError("无法获取股票数据 - 所有数据源都失败")

            if 'close' not in kdata.columns:
                raise ValueError("K线数据缺close列,无法生成信号")
            signal_data = kdata.copy()
            signal_data['signal'] = 0
            _close = pd.to_numeric(signal_data['close'], errors='coerce')
            if _close.notna().sum() < 2:
                raise ValueError("K线close有效数据不足,无法回测")
            # 策略名统一:下拉选项与信号分支对齐,未实现显式报错不静默零信号
            _strategy = {"均线策略": "MA策略"}.get(strategy, strategy)
            if _strategy == "MA策略":
                ma_short = _close.rolling(window=5).mean()
                ma_long = _close.rolling(window=20).mean()
                signal_data.loc[ma_short > ma_long, 'signal'] = 1
                signal_data.loc[ma_short < ma_long, 'signal'] = -1
            elif _strategy == "MACD策略":
                _macd = _close.ewm(span=12, adjust=False).mean() - _close.ewm(span=26, adjust=False).mean()
                _sig = _macd.ewm(span=9, adjust=False).mean()
                signal_data.loc[_macd > _sig, 'signal'] = 1
                signal_data.loc[_macd < _sig, 'signal'] = -1
            elif _strategy == "RSI策略":
                _delta = _close.diff()
                _gain = _delta.where(_delta > 0, 0).rolling(window=14).mean()
                _loss = (-_delta.where(_delta < 0, 0)).rolling(window=14).mean()
                _rsi = 100 - (100 / (1 + _gain / _loss.replace(0, float('nan'))))
                signal_data.loc[_rsi < 30, 'signal'] = 1
                signal_data.loc[_rsi > 70, 'signal'] = -1
            elif _strategy == "布林带策略":
                _ma = _close.rolling(window=20).mean()
                _std = _close.rolling(window=20).std()
                signal_data.loc[_close < _ma - 2 * _std, 'signal'] = 1
                signal_data.loc[_close > _ma + 2 * _std, 'signal'] = -1
            elif _strategy == "KDJ策略":
                if not {'high', 'low'} <= set(signal_data.columns):
                    raise ValueError("KDJ策略缺high/low列")
                _low = pd.to_numeric(signal_data['low'], errors='coerce').rolling(window=9).min()
                _high = pd.to_numeric(signal_data['high'], errors='coerce').rolling(window=9).max()
                _rsv = (_close - _low) / (_high - _low).replace(0, float('nan')) * 100
                _k = _rsv.ewm(com=2).mean()
                signal_data.loc[_k < 20, 'signal'] = 1
                signal_data.loc[_k > 80, 'signal'] = -1
            else:
                raise ValueError(f"策略未实现/不支持: {strategy}")
            if not (signal_data['signal'] != 0).any():
                logger.warning(f"策略 {_strategy} 本区间无非零信号(数据区间内未触发),回测为空仓结果")

            engine = UnifiedBacktestEngine(
                backtest_level=BacktestLevel.PROFESSIONAL)

            result = engine.run_backtest(
                data=signal_data,
                initial_capital=params['initial_cash'],
                position_size=0.9,
                commission_pct=params['commission_rate'],
                slippage_pct=params['slippage']
            )

            # result校验后才报完成:非dict/error/degraded/关键指标非有限一律失败
            import math as _math
            from core.bool_parsing import strict_bool as _sb
            if not isinstance(result, dict) or not result:
                raise ValueError(f"回测引擎返回非法: {type(result).__name__}")
            if result.get('error') or _sb(result.get('degraded')) or _sb(result.get('partial')):
                raise ValueError(f"回测引擎降级/错误: {result.get('error') or result.get('degraded')}")
            if 'success' in result and not _sb(result.get('success')):
                raise ValueError(f"回测引擎success非真: {result.get('success')!r}")
            for _k in ('total_return', 'final_equity'):
                _v = result.get(_k)
                if isinstance(_v, bool) or not isinstance(_v, (int, float)) or not _math.isfinite(float(_v)):
                    raise ValueError(f"回测结果缺失/非有限关键指标: {_k}={_v!r}")
            def _fin(key, default=None):
                _v = result.get(key, default)
                if isinstance(_v, bool) or not isinstance(_v, (int, float)) or not _math.isfinite(float(_v)):
                    return default
                return float(_v)
            metrics = {
                'total_return': _fin('total_return'),
                'annual_return': _fin('annualized_return'),
                'max_drawdown': _fin('max_drawdown'),
                'sharpe_ratio': _fin('sharpe_ratio'),
                'volatility': _fin('volatility'),
                'win_rate': _fin('win_rate'),
                'profit_loss_ratio': _fin('profit_factor'),
                'final_capital': _fin('final_equity'),
                'total_trades': result.get('total_trades', 0)
            }
            metrics = {k: v for k, v in metrics.items() if v is not None}
            QTimer.singleShot(0, self, lambda m=metrics: self.update_backtest_results({'metrics': m}))
            logger.info("回测完成")
            return True
        except Exception as e:
            error_msg = f"回测失败: {str(e)}"
            logger.error(error_msg)
            logger.error(traceback.format_exc())
            self.error_occurred.emit(error_msg)
            return False

    def on_analyze(self):
        """
        统一分析入口，唯一负责参数校验、日志、分析逻辑和UI刷新。所有分析入口（包括AnalysisToolsPanel、菜单栏、工具栏等）都应调用本方法，避免重复实现和分散校验。
        返回分析结果字典。
        """
        self.process_manager.reset()
        self.process_manager.add_step(AnalysisStep('param_check', '参数校验'))
        self.process_manager.add_step(AnalysisStep('data_load', '数据加载'))
        self.process_manager.add_step(AnalysisStep('signal_gen', '信号生成'))
        self.process_manager.add_step(AnalysisStep('performance', '绩效计算'))
        self.process_manager.add_step(AnalysisStep('result', '结果展示'))

        try:
            self.process_manager.start_step('param_check')
            if not self.current_stock or not isinstance(self.current_stock, str) or not self.current_stock.strip():
                self.process_manager.finish_step('param_check', success=False, error='未选择有效的股票代码')
                self.analysis_progress.emit(
                    {'step_id': 'param_check', 'status': 'failed', 'msg': '参数校验失败：未选择有效的股票代码'})
                return {'error': '未选择有效的股票代码'}
            self.process_manager.finish_step('param_check', success=True)
            self.analysis_progress.emit(
                {'step_id': 'param_check', 'status': 'success', 'msg': f'参数校验通过: {self.current_stock.strip()}'})

            self.process_manager.start_step('data_load')
            kdata = None
            from core.containers import get_service_container
            from core.services import StockService, AssetService
            from core.plugin_types import AssetType
            service_container = get_service_container()
            try:
                asset_service = service_container.resolve(AssetService)
                if asset_service:
                    kdata = asset_service.get_historical_data(
                        symbol=self.current_stock.strip(), asset_type=AssetType.STOCK_A, period='D')
            except Exception:
                pass
            if kdata is None or (hasattr(kdata, 'empty') and kdata.empty):
                stock_service = service_container.get_service(StockService)
                if stock_service:
                    kdata = stock_service.get_kdata(self.current_stock.strip())
            if kdata is None or kdata.empty:
                self.process_manager.finish_step('data_load', success=False, error='无法获取股票数据')
                self.analysis_progress.emit(
                    {'step_id': 'data_load', 'status': 'failed', 'msg': '数据加载失败'})
                return {'error': '无法获取股票数据'}
            _stale = bool(getattr(kdata, 'attrs', {}).get('stale', False))
            self.process_manager.finish_step('data_load', success=True)
            self.analysis_progress.emit(
                {'step_id': 'data_load', 'status': 'success',
                 'msg': f'数据加载完成: {len(kdata)} 条' + ('(陈旧数据!)' if _stale else ''),
                 'data_stale': _stale,
                 'data_as_of': getattr(kdata, 'attrs', {}).get('as_of')})

            self.process_manager.start_step('signal_gen')
            try:
                signals_result = self._calculate_signals_impl()
                if not signals_result:
                    self.process_manager.finish_step('signal_gen', success=False, error='信号未生成')
                    self.analysis_progress.emit(
                        {'step_id': 'signal_gen', 'status': 'failed', 'msg': '信号未生成'})
                    return {'error': '信号未生成'}
                if signals_result.get('error'):
                    self.process_manager.finish_step('signal_gen', success=False, error=signals_result['error'])
                    self.analysis_progress.emit(
                        {'step_id': 'signal_gen', 'status': 'failed', 'msg': signals_result['error']})
                    return {'error': signals_result['error']}
                self.process_manager.finish_step('signal_gen', success=True)
                self.analysis_progress.emit(
                    {'step_id': 'signal_gen', 'status': 'success',
                     'msg': '无信号(真空)' if signals_result.get('empty') else '信号生成完成'})
            except Exception as e:
                self.process_manager.finish_step('signal_gen', success=False, error=str(e))
                self.analysis_progress.emit(
                    {'step_id': 'signal_gen', 'status': 'failed', 'msg': f'信号生成失败: {e}'})
                return {'error': str(e)}

            self.process_manager.start_step('performance')
            try:
                if not self._run_backtest_impl():
                    self.process_manager.finish_step('performance', success=False, error='回测失败')
                    self.analysis_progress.emit(
                        {'step_id': 'performance', 'status': 'failed', 'msg': '绩效计算失败: 回测未成功'})
                    return {'error': '回测失败'}
                self.process_manager.finish_step('performance', success=True)
                self.analysis_progress.emit(
                    {'step_id': 'performance', 'status': 'success', 'msg': '绩效计算完成'})
            except Exception as e:
                self.process_manager.finish_step('performance', success=False, error=str(e))
                self.analysis_progress.emit(
                    {'step_id': 'performance', 'status': 'failed', 'msg': f'绩效计算失败: {e}'})
                return {'error': str(e)}

            self.process_manager.start_step('result')
            self.process_manager.finish_step('result', success=True)
            self.analysis_progress.emit(
                {'step_id': 'result', 'status': 'success', 'msg': '结果展示完成'})
            return {'status': 'completed'}

        except Exception as e:
            logger.error(f"分析流程异常: {e}")
            self.analysis_progress.emit(
                {'step_id': 'result', 'status': 'failed', 'msg': f'分析失败: {e}'})
            return {'error': str(e)}

    def set_parameters(self, params: Dict[str, Any]):
        """
        外部设置参数控件的值，实现参数同步。
        Args:
            params: 参数字典 {控件名: 值}
        """
        results={}
        for name, value in params.items():
            control = self.param_controls.get(name)
            if control is None:
                results[name]='unknown'; continue
            try:
                if hasattr(control, 'setValue'):
                    control.setValue(value)
                    _got=control.value() if hasattr(control,'value') else value
                    results[name]='ok' if _got==value else f'clamped:{_got!r}'
                elif hasattr(control, 'setText'):
                    control.setText(str(value)); results[name]='ok'
                else: results[name]='unsupported'
            except Exception as e:
                results[name]=f'error:{e}'
        self.last_set_parameters_result=results
        return results

    def set_status_message(self, message: str, error: bool = False):
        """
        兼容BaseAnalysisPanel的状态信息显示方法。
        Args:
            message: 状态信息
            error: 是否为错误信息
        """
        # 这里只做日志记录，或可扩展为UI提示
        if True:  # 使用Loguru日志
            if error:
                logger.error(message)
            else:
                logger.info(message)
        # 可扩展为弹窗或状态栏提示

    def _execute_analysis(self, strategy: str, params: dict) -> dict:
        """优化分析逻辑，提升性能和健壮性，标准化结果结构。"""
        import numpy as np
        results = {'strategy': strategy, 'signals': None,
                   'indicators': {}, 'metrics': {}, 'error': None}
        if not isinstance(params, dict):
            results['error'] = "分析参数须为 dict"
            return results
        params = dict(params)  # 不原地改调用方入参
        try:
            # 参数类型和范围校验
            def _finite_num(val):
                # bool/NaN/inf/垃圾拒绝并披露,不静默回退/钳位冒充已评估
                # (NaN 阈值此前恒无信号且 error=None)
                if isinstance(val, bool):
                    raise ValueError(f"参数非法(bool): {val!r}")
                try:
                    v = float(val)
                except (TypeError, ValueError):
                    raise ValueError(f"参数非法: {val!r}")
                import math as _m
                if not _m.isfinite(v):
                    raise ValueError(f"参数非有限: {val!r}")
                return v

            def safe_int(val, default, minv=None, maxv=None):
                v = int(_finite_num(val))
                if minv is not None:
                    v = max(v, minv)
                if maxv is not None:
                    v = min(v, maxv)
                return v

            def safe_float(val, default, minv=None, maxv=None):
                v = _finite_num(val)
                if minv is not None:
                    v = max(v, minv)
                if maxv is not None:
                    v = min(v, maxv)
                return v

            # K线数据缓存（按股票+周期）
            stock = params.get('stock')
            if isinstance(stock, dict):
                _aliases = [stock[k] for k in
                            ('code', 'stock', 'symbol', 'stock_code', 'ts_code')
                            if k in stock and stock[k] is not None
                            and str(stock[k]).strip() != '']
                if not _aliases:
                    results['error'] = "股票代码缺失(code/stock/symbol 均无),无法分析"
                    self.set_status_message(results['error'], error=True)
                    return results
                from core.symbol_identity import identity_conflict
                if identity_conflict(_aliases):
                    results['error'] = f"股票身份别名冲突,拒绝静默取一: {_aliases!r}"
                    self.set_status_message(results['error'], error=True)
                    return results
                stock_code = _aliases[0]
            else:
                stock_code = stock
            if not isinstance(stock_code, str) or not stock_code.strip():
                results['error'] = "股票代码无效，无法分析"
                self.set_status_message(results['error'], error=True)
                return results
            stock_code = stock_code.strip()
            params['stock'] = stock_code  # 本地副本,保证后续都是字符串
            logger.info(f"准备回测股票:{stock_code}")
            _period = params.get('period', 'D')
            cache_key = (f"{stock_code}_{_period}_{params.get('start_date')}_"
                         f"{params.get('end_date')}_{params.get('adjust', '')}")
            if not hasattr(self, '_kdata_cache'):
                self._kdata_cache = {}
            import time as _time
            _entry = self._kdata_cache.get(cache_key)
            data = None
            if isinstance(_entry, tuple) and len(_entry) == 2:
                if is_fresh_ts(_entry[1], 300):  # 5分钟TTL,不无限复用陈旧
                    data = _entry[0].copy() if hasattr(_entry[0],'copy') else __import__('copy').deepcopy(_entry[0])
                else:
                    del self._kdata_cache[cache_key]
            if data is None or data.empty:
                # 通过服务容器获取股票数据（TET模式优先）
                from core.services import AssetService
                from core.plugin_types import AssetType

                service_container = get_service_container()

                #  优先尝试AssetService（TET模式）
                try:
                    asset_service = service_container.resolve(AssetService)
                    if asset_service:
                        # 日期/复权必须真传真执行,不得只进缓存键冒充所请求口径
                        _adj = params.get('adjust') or None
                        data = asset_service.get_historical_data(
                            symbol=stock_code,
                            asset_type=AssetType.STOCK_A,
                            period=_period,
                            start_date=params.get('start_date'),
                            end_date=params.get('end_date'),
                            adj_type=_adj,
                        )
                        if data is not None and not data.empty:
                            _a=getattr(data,'attrs',{}) or {}
                            if not (_a.get('partial') or _a.get('degraded') or _a.get('is_degraded') or _a.get('stale') or _a.get('error')):
                                _a=getattr(data,'attrs',{}) or {}
                                if not (_a.get('partial') or _a.get('degraded') or _a.get('is_degraded') or _a.get('stale') or _a.get('error')):
                                    self._kdata_cache[cache_key] = (data.copy(), _time.time())
                                    while len(self._kdata_cache) > 128:
                                        self._kdata_cache.pop(next(iter(self._kdata_cache)))
                            logger.info(f" 分析缓存TET模式: {stock_code} | 记录数: {len(data)}")
                except Exception as e:
                    logger.warning(f" 分析TET模式失败: {e}")
                    data = None

                #  降级到StockService(不支持复权口径时拒绝冒充)
                if (data is None or (hasattr(data, 'empty') and data.empty)) and params.get('adjust') in ('qfq', 'hfq'):
                    logger.warning(f" StockService降级不支持复权口径{params.get('adjust')},拒绝以未复权数据冒充")
                    data = None
                elif data is None or (hasattr(data, 'empty') and data.empty):
                    stock_service = service_container.get_service(StockService)
                    if stock_service:
                        try:
                            data = stock_service.get_kdata(stock_code, period=_period)
                        except TypeError:
                            # 旧签名只支持日线: 非日线请求不得拿日线冒充
                            data = stock_service.get_kdata(stock_code) if _period in ('D', '1d', 'daily') else None
                        if data is not None and not data.empty:
                            # 按请求日期切片后再缓存,键与实际口径一致
                            _sd, _ed = params.get('start_date'), params.get('end_date')
                            if _sd or _ed:
                                _idx = data['date'] if 'date' in data.columns else data.index
                                _mask = [True] * len(data)
                                import pandas as _pd
                                _dates = _pd.to_datetime(_idx, errors='coerce')
                                if _sd:
                                    _mask = [m and (d >= _pd.to_datetime(_sd)) for m, d in zip(_mask, _dates)]
                                if _ed:
                                    _mask = [m and (d <= _pd.to_datetime(_ed)) for m, d in zip(_mask, _dates)]
                                data = data[_mask]
                            _a={}
                            if data is not None and not data.empty:
                                _a=getattr(data,'attrs',{}) or {}
                            if data is not None and not data.empty and not (_a.get('partial') or _a.get('degraded') or _a.get('is_degraded') or _a.get('stale') or _a.get('error')):
                                _a=getattr(data,'attrs',{}) or {}
                                if not (_a.get('partial') or _a.get('degraded') or _a.get('is_degraded') or _a.get('stale') or _a.get('error')):
                                    self._kdata_cache[cache_key] = (data.copy(), _time.time())
                                    while len(self._kdata_cache) > 128:
                                        self._kdata_cache.pop(next(iter(self._kdata_cache)))
                                logger.info(f" 分析缓存StockService: {stock_code} | 记录数: {len(data)}")
            if data is None or data.empty:
                results['error'] = f"{stock_code}股票K线数据为空，无法分析"
                self.set_status_message(results['error'], error=True)
                return results
            # 策略名统一:下拉MA策略=均线策略,形态分析策略=形态分析
            strategy = {"MA策略": "均线策略", "形态分析策略": "形态分析"}.get(strategy, strategy)
            results['strategy'] = strategy
            # --- 均线策略 ---
            if strategy == "均线策略":
                fast = safe_int(params.get('快线周期', 5), 5, 1, 120)
                slow = safe_int(params.get('慢线周期', 20), 20, 5, 250)
                ma_short = data['close'].rolling(window=fast).mean()
                ma_long = data['close'].rolling(window=slow).mean()
                signals = pd.Series(0, index=data.index)
                signals[ma_short > ma_long] = 1
                signals[ma_short < ma_long] = -1
                results['signals'] = signals
                results['indicators'] = {
                    'MA_short': ma_short, 'MA_long': ma_long}
            # --- MACD策略 ---
            elif strategy == "MACD策略":
                fast = safe_int(params.get('快线周期', 12), 12, 5, 50)
                slow = safe_int(params.get('慢线周期', 26), 26, 10, 100)
                signal_p = safe_int(params.get('信号周期', 9), 9, 2, 20)
                exp1 = data['close'].ewm(span=fast, adjust=False).mean()
                exp2 = data['close'].ewm(span=slow, adjust=False).mean()
                macd = exp1 - exp2
                signal = macd.ewm(span=signal_p, adjust=False).mean()
                signals = pd.Series(0, index=data.index)
                signals[macd > signal] = 1
                signals[macd < signal] = -1
                results['signals'] = signals
                results['indicators'] = {'MACD': macd, 'Signal': signal}
            # --- RSI策略 ---
            elif strategy == "RSI策略":
                period = safe_int(params.get('周期', 14), 14, 5, 30)
                overbought = safe_float(params.get('超买阈值', 70), 70, 50, 90)
                oversold = safe_float(params.get('超卖阈值', 30), 30, 10, 50)
                delta = data['close'].diff()
                gain = (delta.where(delta > 0, 0)).rolling(
                    window=period).mean()
                loss = (-delta.where(delta < 0, 0)
                        ).rolling(window=period).mean()
                rs = gain / loss
                rsi = 100 - (100 / (1 + rs))
                signals = pd.Series(0, index=data.index)
                signals[rsi < oversold] = 1
                signals[rsi > overbought] = -1
                results['signals'] = signals
                results['indicators'] = {'RSI': rsi}
            # --- 布林带策略 ---
            elif strategy == "布林带策略":
                period = safe_int(params.get('周期', 20), 20, 5, 60)
                stdv = safe_float(params.get('标准差倍数', 2), 2, 1, 3)
                ma = data['close'].rolling(window=period).mean()
                std = data['close'].rolling(window=period).std()
                upper = ma + stdv * std
                lower = ma - stdv * std
                signals = pd.Series(0, index=data.index)
                signals[data['close'] < lower] = 1
                signals[data['close'] > upper] = -1
                results['signals'] = signals
                results['indicators'] = {
                    'MA': ma, 'Upper': upper, 'Lower': lower}
            # --- KDJ策略 ---
            elif strategy == "KDJ策略":
                period = safe_int(params.get('周期', 9), 9, 5, 30)
                kf = safe_float(params.get('K平滑', 2), 2, 0.1, 1.0)
                df = safe_float(params.get('D平滑', 2), 2, 0.1, 1.0)
                low_min = data['low'].rolling(window=period).min()
                high_max = data['high'].rolling(window=period).max()
                rsv = (data['close'] - low_min) / (high_max - low_min) * 100
                k = rsv.ewm(com=kf).mean()
                d = k.ewm(com=df).mean()
                j = 3 * k - 2 * d
                signals = pd.Series(0, index=data.index)
                signals[k < 20] = 1
                signals[k > 80] = -1
                results['signals'] = signals
                results['indicators'] = {'K': k, 'D': d, 'J': j}
            # --- 形态分析 ---
            elif strategy == "形态分析":
                from analysis.pattern_recognition import PatternRecognizer
                recognizer = PatternRecognizer()
                kdata_for_pattern = data
                if isinstance(data, pd.DataFrame) and 'code' not in data.columns:
                    code = stock_code
                    if code:
                        kdata_for_pattern = data.copy()
                        kdata_for_pattern['code'] = code
                pattern_signals = recognizer.get_pattern_signals(
                    kdata_for_pattern)
                results['signals'] = pattern_signals
                results['indicators'] = {}
            # --- DX策略 ---
            elif strategy == "DX策略":
                period = safe_int(params.get('周期', 14), 14, 5, 30)
                threshold = safe_float(params.get('ADX阈值', 25), 25, 10, 50)
                high = data['high']
                low = data['low']
                close = data['close']
                tr1 = high - low
                tr2 = abs(high - close.shift(1))
                tr3 = abs(low - close.shift(1))
                tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
                atr = tr.rolling(window=period).mean()
                up_move = high - high.shift(1)
                down_move = low.shift(1) - low
                plus_dm = np.where((up_move > down_move) &
                                   (up_move > 0), up_move, 0)
                minus_dm = np.where((down_move > up_move) &
                                    (down_move > 0), down_move, 0)
                plus_di = 100 * \
                    pd.Series(plus_dm).ewm(alpha=1/period,
                                           adjust=False).mean() / atr
                minus_di = 100 * \
                    pd.Series(minus_dm).ewm(
                        alpha=1/period, adjust=False).mean() / atr
                dx = 100 * np.abs(plus_di - minus_di) / (plus_di + minus_di)
                adx = pd.Series(dx).ewm(alpha=1/period, adjust=False).mean()
                signals = pd.Series(0, index=data.index)
                signals[(adx > threshold) & (plus_di > minus_di)] = 1
                signals[(adx > threshold) & (plus_di < minus_di)] = -1
                results['signals'] = signals
                results['indicators'] = {
                    'ADX': adx, 'DX': dx, '+DI': plus_di, '-DI': minus_di}
            else:
                results['error'] = f"策略未实现/不支持: {strategy}"
                self.set_status_message(results['error'], error=True)
            return results
        except Exception as e:
            results['error'] = f"分析逻辑异常: {str(e)}"
            self.set_status_message(results['error'], error=True)
            return results

    def export_batch_results(self, results, filename=None):
        """
        导出批量分析/回测结果为Excel/CSV，结构化包含所有参数、绩效、风险、分组等信息。
        Args:
            results: 批量分析结果列表
            filename: 导出文件名（可选）
        """
        if not results:
            return
        df = pd.DataFrame([{
            **r.get('params', {}),
            'code': r.get('code'),
            'strategy': r.get('strategy'),
            **(r.get('result', {}).get('performance', {})),
            **(r.get('result', {}).get('risk', {})),
            'error': r.get('error', '')
        } for r in results])
        if not filename:
            filename = 'batch_results.xlsx'
        if filename.endswith('.csv'):
            df.to_csv(filename, index=False)
        else:
            df.to_excel(filename, index=False)

    def plot_batch_results(self, results, group_by='strategy', metric='annual_return'):
        """
        批量结果区自动生成分组对比图（柱状图、热力图、折线图），支持多策略/多参数/多股票横向对比。
        Args:
            results: 批量分析结果列表
            group_by: 分组字段
            metric: 绩效指标字段
        """
        import matplotlib.pyplot as plt
        if not results:
            return
        df = pd.DataFrame([{
            **r.get('params', {}),
            'code': r.get('code'),
            'strategy': r.get('strategy'),
            **(r.get('result', {}).get('performance', {})),
            **(r.get('result', {}).get('risk', {})),
            'error': r.get('error', '')
        } for r in results])
        if group_by in df.columns and metric in df.columns:
            grouped = df.groupby(group_by)[
                metric].mean().sort_values(ascending=False)
            grouped.plot(kind='bar', title=f'{metric} by {group_by}')
            plt.ylabel(metric)
            plt.tight_layout()
            plt.show()

    def run_batch_analysis(self, stock_list, strategy_list, param_grid, progress_callback=None, distributed_backend=None, remote_nodes=None):
        """
        批量分析/回测，支持本地/dask/ray执行（celery未接入,明示报错）。progress_callback(done,total)中done为成功数,满格才代表全成功;明细见self.last_batch_summary。
        Args:
            stock_list: 股票代码列表
            strategy_list: 策略名称列表
            param_grid: 参数组合列表（每个为dict）
            progress_callback: 进度回调函数，参数(已完成数, 总数)
            distributed_backend: 分布式后端（可选'dask'/'celery'/'ray'）
            remote_nodes: 远程节点地址列表（可选）
        Returns:
            results: 所有分析结果列表
        """
        results = []
        total = len(stock_list) * len(strategy_list) * len(param_grid)
        if total == 0:
            raise ValueError("批量分析任务为空: stock/strategy/param_grid 至少一项为空")
        if distributed_backend not in (None, 'local', 'dask', 'ray'):
            # 未知后端/celery不静默降级本地冒充分布式
            raise ValueError(f"不支持的分布式后端: {distributed_backend!r}（支持 local/dask/ray）")
        def _finish(res_list):
            ok = sum(1 for r in res_list if isinstance(r, dict)
                     and not r.get('error')
                     and not (isinstance(r.get('result'), dict) and r['result'].get('error')))
            self.last_batch_summary = {'total': total, 'succeeded': ok,
                                       'failed': total - ok}
            if progress_callback:
                progress_callback(ok, total)
            return res_list
        if distributed_backend == 'dask':
            try:
                from dask.distributed import Client
                client = Client(remote_nodes[0] if remote_nodes else None)
                import dask.dataframe as dd
                import dask

                def single_task(code, strategy, params):
                    # 使用服务容器获取交易服务
                    from core.containers import get_service_container
                    from core.services.trading_service import TradingService
                    service_container = get_service_container()
                    ts = service_container.resolve(TradingService)
                    if not ts:
                        return {'code': code, 'strategy': strategy, 'params': params, 'error': '交易服务不可用'}
                    if ts and hasattr(ts, 'set_current_stock'):
                        ts.set_current_stock(code)
                    if ts and hasattr(ts, 'get_kdata'):
                        kdata = ts.get_kdata(code)
                    p = dict(params)
                    p['strategy'] = strategy
                    # 使用直接调用 UnifiedBacktestEngine 的方式（替代不存在的 ts.run_backtest）
                    try:
                        from backtest.unified_backtest_engine import UnifiedBacktestEngine, BacktestLevel
                        if kdata is not None and not kdata.empty:
                            signal_data = kdata.copy()
                            signal_data['signal'] = 0
                            engine = UnifiedBacktestEngine(backtest_level=BacktestLevel.PROFESSIONAL)
                            result = engine.run_backtest(
                                data=signal_data,
                                initial_capital=p.get('initial_cash', 100000),
                                commission_pct=p.get('commission_rate', 0.00025),
                                slippage_pct=p.get('slippage', 0.001)
                            )
                            res = result.to_dict() if hasattr(result, 'to_dict') else result
                        else:
                            res = {'error': '无法获取股票数据'}
                    except Exception as e:
                        res = {'error': f'回测执行失败: {str(e)}'}
                    return {'code': code, 'strategy': strategy, 'params': p, 'result': res}
                tasks = [dask.delayed(single_task)(code, strategy, params)
                         for code in stock_list for strategy in strategy_list for params in param_grid]
                futures = dask.persist(*tasks)
                results = client.gather(futures)
                return _finish(results)
            except Exception as e:
                if progress_callback:
                    progress_callback(0, total)
                return [{'error': f'dask分布式执行失败: {str(e)}'}]
        elif distributed_backend == 'ray':
            try:
                import ray
                if not ray.is_initialized():
                    ray.init(address=remote_nodes[0] if remote_nodes else None)

                @ray.remote
                def single_task(code, strategy, params):
                    # 使用服务容器获取交易服务
                    from core.containers import get_service_container
                    from core.services.trading_service import TradingService
                    service_container = get_service_container()
                    ts = service_container.resolve(TradingService)
                    if not ts:
                        return {'code': code, 'strategy': strategy, 'params': params, 'error': '交易服务不可用'}
                    if ts and hasattr(ts, 'set_current_stock'):
                        ts.set_current_stock(code)
                    if ts and hasattr(ts, 'get_kdata'):
                        kdata = ts.get_kdata(code)
                    p = dict(params)
                    p['strategy'] = strategy
                    # 使用直接调用 UnifiedBacktestEngine 的方式
                    try:
                        from backtest.unified_backtest_engine import UnifiedBacktestEngine, BacktestLevel
                        if kdata is not None and not kdata.empty:
                            signal_data = kdata.copy()
                            signal_data['signal'] = 0
                            engine = UnifiedBacktestEngine(backtest_level=BacktestLevel.PROFESSIONAL)
                            result = engine.run_backtest(
                                data=signal_data,
                                initial_capital=p.get('initial_cash', 100000),
                                commission_pct=p.get('commission_rate', 0.00025),
                                slippage_pct=p.get('slippage', 0.001)
                            )
                            res = result.to_dict() if hasattr(result, 'to_dict') else result
                        else:
                            res = {'error': '无法获取股票数据'}
                    except Exception as e:
                        res = {'error': f'回测执行失败: {str(e)}'}
                    return {'code': code, 'strategy': strategy, 'params': p, 'result': res}
                tasks = [single_task.remote(
                    code, strategy, params) for code in stock_list for strategy in strategy_list for params in param_grid]
                results = ray.get(tasks)
                return _finish(results)
            except Exception as e:
                if progress_callback:
                    progress_callback(0, total)
                return [{'error': f'ray分布式执行失败: {str(e)}'}]
        else:
            # 本地多线程 - 使用ThreadPoolExecutor确保结果可靠返回
            futures = []
            with ThreadPoolExecutor(max_workers=os.cpu_count() or 4) as executor:
                for code in stock_list:
                    for strategy in strategy_list:
                        for params in param_grid:
                            def task(c=code, s=strategy, p=params):
                                try:
                                    from core.containers import get_service_container as _gsc
                                    from core.services.trading_service import TradingService
                                    service_container = _gsc()
                                    ts = service_container.resolve(TradingService)
                                    if not ts:
                                        return {'code': c, 'strategy': s, 'params': p, 'error': '交易服务不可用'}

                                    kdata = None
                                    if ts and hasattr(ts, 'set_current_stock'):
                                        ts.set_current_stock(c)
                                    if ts and hasattr(ts, 'get_kdata'):
                                        kdata = ts.get_kdata(c)
                                    pdict = dict(p)
                                    pdict['strategy'] = s
                                    try:
                                        from backtest.unified_backtest_engine import UnifiedBacktestEngine, BacktestLevel
                                        if kdata is not None and not kdata.empty:
                                            signal_data = kdata.copy()
                                            signal_data['signal'] = 0
                                            engine = UnifiedBacktestEngine(backtest_level=BacktestLevel.PROFESSIONAL)
                                            result = engine.run_backtest(
                                                data=signal_data,
                                                initial_capital=pdict.get('initial_cash', 100000),
                                                commission_pct=pdict.get('commission_rate', 0.00025),
                                                slippage_pct=pdict.get('slippage', 0.001)
                                            )
                                            res = result.to_dict() if hasattr(result, 'to_dict') else result
                                        else:
                                            res = {'error': '无法获取股票数据'}
                                    except Exception as e:
                                        res = {'error': f'回测执行失败: {str(e)}'}
                                    return {'code': c, 'strategy': s, 'params': pdict, 'result': res}
                                except Exception as e:
                                    return {'code': c, 'strategy': s, 'params': p, 'error': str(e)}

                            futures.append(executor.submit(task))

                for future in as_completed(futures):
                    results.append(future.result())
            return _finish(results)

    def register_custom_indicator(self, name: str, func):
        """
        注册自定义指标，插件化扩展。
        Args:
            name: 指标名称
            func: 计算函数
        """
        from gui.ui_components import BaseAnalysisPanel
        BaseAnalysisPanel.register_custom_indicator(name, func)

    def update_results(self, results: dict):
        """
        统一展示分析/回测结果，兼容分组、表格和图表展示。
        Args:
            results: 分析或回测结果字典
        """
        # 1. 分组展示绩效/风险/交易指标（如有results_area可扩展）
        perf = results.get('metrics') or results.get('performance') or {}
        risk = results.get('risk', {})
        trade = results.get('trade', {})
        # 可选：如有results_area文本区可展示详细分组信息
        if hasattr(self, 'results_area') and self.results_area:
            self.results_area.clear()

            def show_group(title, data):
                if data:
                    lines = [f"<b>{title}：</b>"]
                    lines.extend(
                        f"{k}: {v:.4f}" if isinstance(v, float) else f"{k}: {v}"
                        for k, v in data.items()
                    )
                    text = "<br>".join(lines) + "<br>"
                    self.results_area.append(text)
            show_group("收益类指标", perf)
            show_group("风险类指标", risk)
            show_group("交易类指标", trade)
            if 'signals' in results:
                self.results_area.append(
                    "<b>信号明细：</b><br>" + str(results['signals']))
            if 'analysis' in results:
                self.results_area.append(
                    "<b>分析结果：</b><br>" + str(results['analysis']))
        # 2. 自动填充表格（兼容原有update_backtest_results）
        if hasattr(self, 'update_backtest_results'):
            self.update_backtest_results(results)
        # 3. 可选：驱动图表联动（如有chart_widget）
        parent = self.parent()
        chart_widget = getattr(parent, 'chart_widget', None)
        if chart_widget:
            if 'equity_curve' in results:
                chart_widget.update_chart(
                    {'equity_curve': results['equity_curve']})
            if 'drawdown_curve' in results:
                chart_widget.update_chart(
                    {'drawdown_curve': results['drawdown_curve']})
            if 'returns_histogram' in results:
                chart_widget.update_chart(
                    {'returns_histogram': results['returns_histogram']})
            if 'signals' in results:
                chart_widget.plot_signals(results['signals'])
            if 'pattern_signals' in results:
                chart_widget.plot_patterns(results['pattern_signals'])
        # 4. 分组对比（如有group_results）
        group_results = results.get('group_results', None)
        if group_results and hasattr(self, 'results_area') and self.results_area:
            self.results_area.append("<b>分组对比：</b><br>")
            for group, group_metric in group_results.items():
                self.results_area.append(f"<u>{group}</u>:<br>")
                for k, v in group_metric.items():
                    if isinstance(v, float):
                        self.results_area.append(f"{k}: {v:.4f}")
                    else:
                        self.results_area.append(f"{k}: {v}")
            if chart_widget and hasattr(chart_widget, 'plot_group_comparison'):
                chart_widget.plot_group_comparison(group_results)

    # 交易功能辅助方法
    def _init_position_price_timer(self):
        """初始化持仓价格定时批量刷新器"""
        self._position_price_timer = QTimer(self)
        self._position_price_timer.timeout.connect(self._refresh_all_positions_prices)
        self._position_price_timer.start(5000)

    def _refresh_all_positions_prices(self):
        """定时批量刷新所有持仓的实时价格(iter220B:失败显陈旧不留旧值)"""
        if not self.current_positions or not self.isVisible():
            return  # 隐藏标签页不逐持仓发网络请求(迭代109)
        try:
            for position in self.current_positions:
                price = self._get_current_price(stock_code=position.get('stock_code'))
                if price is not None:
                    position['current_price'] = price
                    position['price_stale'] = False
                else:
                    position['current_price'] = None
                    position['price_stale'] = True
            self._update_position_table(refetch=False)  # 不双倍取价
        except Exception as e:
            logger.error(f"批量刷新持仓价格失败: {e}")

    def _get_current_price(self, stock_code: Optional[str] = None) -> Optional[float]:
        """现价(iter220B):只接受新鲜身份互核实时 quote。

        实时失败/陈旧/错票返回 None,历史末根 close 不冒充现价进下单;
        最近收盘价见 _get_last_close_price,仅作标注参考。
        """
        try:
            target_stock = stock_code if stock_code else self.current_stock
            if not target_stock:
                return None
            from core.plugin_types import AssetType
            # AssetService 实时(TET 优先),回读再互核不盲信
            try:
                from core.containers import get_service_container
                from core.services import AssetService
                asset_service = get_service_container().resolve(AssetService)
                if asset_service:
                    realtime_data = asset_service.get_real_time_data(
                        symbols=[target_stock],
                        asset_type=AssetType.STOCK_A)
                    _p = _fresh_price_from_realtime(target_stock, realtime_data)
                    if _p is not None:
                        return _p
            except Exception as e:
                logger.warning(f"AssetService实时现价失败: {e}")
            # 传统 uni_plugin 实时,同样新鲜+身份互核
            try:
                from core.services.unified_data_manager import (
                    get_unified_data_manager)
                data_manager = get_unified_data_manager()
                uni_plugin = data_manager.get_uni_plugin_manager() \
                    if data_manager else None
                if uni_plugin:
                    realtime_result = uni_plugin.get_real_time_data(
                        symbols=[target_stock],
                        asset_type=AssetType.STOCK_A)
                    _p = _fresh_price_from_realtime(
                        target_stock, realtime_result)
                    if _p is not None:
                        return _p
            except Exception as e:
                logger.error(f"传统模式实时现价失败: {e}")
            return None
        except Exception as e:
            logger.error(f"获取当前价格失败: {str(e)}")
            return None

    def _get_last_close_price(self, stock_code: Optional[str] = None):
        """最近收盘价参考(iter220B):标注最近收盘价,不进现价/下单。

        返回 {'price': float, 'date': str|None, 'label': '最近收盘价'}|None。
        """
        import math as _math
        target_stock = stock_code if stock_code else getattr(
            self, 'current_stock', None)
        if not target_stock:
            return None

        def _from_kdata(kdata):
            if kdata is None or len(kdata) == 0:
                return None
            if hasattr(kdata, 'iloc'):  # DataFrame
                # 身份列在场须与目标一致,错票历史不贴标签
                for _col in ('symbol', 'code', 'stock_code', 'ts_code'):
                    if _col in kdata.columns:
                        from core.symbol_identity import symbols_match
                        _vals = [v for v in kdata[_col].dropna().unique()
                                 if str(v).strip()]
                        if _vals and any(not symbols_match(v, target_stock)
                                         for v in _vals):
                            return None
                _row = kdata.iloc[-1]
                _v = float(_row['close'])
                _date = None
                for _col in ('date', 'datetime', 'trade_date', 'time'):
                    if _col in kdata.columns and _row.get(_col) is not None:
                        _date = str(_row.get(_col))[:10]
                        break
                if _date is None:
                    _idx = kdata.index[-1]
                    if not isinstance(_idx, (int, float)):
                        _date = str(_idx)[:10]
            else:  # KData 列表
                _last = kdata[-1]
                _v = float(_last.close)
                _date = str(getattr(_last, 'date', '') or '')[:10] or None
            if not _math.isfinite(_v) or _v <= 0:
                return None
            return {'price': _v, 'date': _date, 'label': '最近收盘价'}

        try:
            from core.containers import get_service_container
            from core.services import AssetService
            from core.plugin_types import AssetType
            asset_service = get_service_container().resolve(AssetService)
            if asset_service:
                _r = _from_kdata(asset_service.get_historical_data(
                    symbol=target_stock, asset_type=AssetType.STOCK_A,
                    period='D'))
                if _r is not None:
                    return _r
        except Exception as e:
            logger.warning(f"最近收盘价 AssetService 失败: {e}")
        try:
            from core.services.unified_data_manager import (
                get_unified_data_manager)
            data_manager = get_unified_data_manager()
            if data_manager:
                return _from_kdata(
                    data_manager.get_kdata(target_stock, period='D'))
        except Exception as e:
            logger.error(f"最近收盘价传统模式失败: {e}")
        return None

    def _no_fresh_price_text(self, action: str) -> str:
        """无新鲜现价提示:历史收盘只作标注参考,不作下单价。"""
        _ref = self._get_last_close_price()
        _suffix = ''
        if _ref is not None:
            _suffix = (f"（参考最近收盘价 {_ref['price']:.2f}"
                       + (f"，{_ref['date']}" if _ref.get('date') else '')
                       + "，不作现价下单）")
        return f"无法获取新鲜实时价格，{action}已取消{_suffix}"


    def _get_position(self, stock_code: str) -> Optional[Dict[str, Any]]:
        """获取指定股票的持仓信息"""
        try:
            for position in self.current_positions:
                if position['stock_code'] == stock_code:
                    return position
            return None

        except Exception as e:
            logger.error(f"获取持仓信息失败: {str(e)}")
            return None

    def _update_position(self, trade_record: Dict[str, Any]):
        """更新持仓信息"""
        try:
            stock_code = trade_record['stock_code']
            trade_type = trade_record['type']
            quantity = trade_record['quantity']
            price = trade_record['price']

            # 查找现有持仓
            position = self._get_position(stock_code)

            if trade_type == 'BUY':
                if position:
                    # 更新持仓
                    total_cost = position['cost'] * \
                        position['quantity'] + price * quantity
                    total_quantity = position['quantity'] + quantity
                    position['cost'] = total_cost / total_quantity
                    position['quantity'] = total_quantity
                else:
                    # 新增持仓
                    self.current_positions.append({
                        'stock_code': stock_code,
                        'stock_name': stock_code,  # 简化处理
                        'quantity': quantity,
                        'cost': price,
                        'current_price': price
                    })

            elif trade_type == 'SELL':
                if position:
                    position['quantity'] -= quantity
                    if position['quantity'] <= 0:
                        # 清仓
                        self.current_positions.remove(position)

            # 更新持仓表格显示
            self._update_position_table()

        except Exception as e:
            logger.error(f"更新持仓信息失败: {str(e)}")

    def _record_trade(self, trade_record: Dict[str, Any]):
        """记录交易记录"""
        try:
            row = self.trade_table.rowCount()
            self.trade_table.setRowCount(row + 1)

            self.trade_table.setItem(row, 0, QTableWidgetItem(
                trade_record['time'].strftime('%Y-%m-%d %H:%M:%S')
            ))
            self.trade_table.setItem(
                row, 1, QTableWidgetItem(trade_record['stock_code']))
            self.trade_table.setItem(
                row, 2, QTableWidgetItem(trade_record['type']))
            self.trade_table.setItem(row, 3, QTableWidgetItem(
                f"{trade_record['price']:.2f}"))
            self.trade_table.setItem(
                row, 4, QTableWidgetItem(str(trade_record['quantity'])))
            self.trade_table.setItem(row, 5, QTableWidgetItem(
                f"{trade_record['amount']:.2f}"))
            self.trade_table.setItem(
                row, 6, QTableWidgetItem(f"{trade_record['fee']:.2f}"))

            self.trade_table.resizeColumnsToContents()

        except Exception as e:
            logger.error(f"记录交易失败: {str(e)}")

    def _update_position_table(self, refetch: bool = True):
        """更新持仓表格显示"""
        try:
            self.position_table.setRowCount(len(self.current_positions))

            for i, position in enumerate(self.current_positions):
                current_price = (self._get_current_price(stock_code=position['stock_code'])
                                 if refetch else position.get('current_price'))
                if current_price is not None:
                    position['current_price'] = current_price
                    position['price_stale'] = False
                elif refetch:
                    # iter220B: 刷新失败显陈旧,不留旧现价冒充
                    position['current_price'] = None
                    position['price_stale'] = True
                    current_price = None

                import math as _m
                _cost = position.get('cost') or 0
                if (isinstance(_cost,(int,float)) and _m.isfinite(_cost) and _cost > 0
                        and isinstance(current_price,(int,float)) and _m.isfinite(current_price)
                        and current_price > 0):
                    profit_loss = (current_price - _cost) / _cost * 100
                else:
                    profit_loss = None  # 缺价显N/A, 不编造-100%

                self.position_table.setItem(
                    i, 0, QTableWidgetItem(position['stock_code']))
                self.position_table.setItem(
                    i, 1, QTableWidgetItem(position['stock_name']))
                self.position_table.setItem(
                    i, 2, QTableWidgetItem(str(position['quantity'])))
                self.position_table.setItem(
                    i, 3, QTableWidgetItem(f"{position['cost']:.2f}"))
                self.position_table.setItem(
                    i, 4, QTableWidgetItem(
                        f"{current_price:.2f}" if current_price
                        else ("陈旧" if position.get('price_stale') else "N/A")))

                profit_item = QTableWidgetItem(f"{profit_loss:.2f}%" if profit_loss is not None else "N/A")
                if profit_loss is not None and profit_loss > 0:
                    profit_item.setForeground(QColor('red'))
                elif profit_loss is not None and profit_loss < 0:
                    profit_item.setForeground(QColor('green'))
                self.position_table.setItem(i, 5, profit_item)

            self.position_table.resizeColumnsToContents()

        except Exception as e:
            logger.error(f"更新持仓表格失败: {str(e)}")

    def _get_pending_orders(self):
        """None=查询失败/服务不可用(未知),[]=确认无待撤订单"""
        try:
            if self._trading_service:
                active_orders = self._trading_service.get_active_orders()
                return [
                    {
                        'id': o.order_id,
                        'stock_code': o.symbol,
                        'type': o.side.value.upper(),
                        'price': float(o.price) if o.price else 0.0,
                        'quantity': o.quantity,
                        'status': o.status.value.upper()
                    }
                    for o in active_orders
                ]
            return None

        except Exception as e:
            logger.error(f"获取待处理订单失败: {str(e)}")
            return None

    def _cancel_order(self, order_id: str):
        max_retries = 2
        last_error = None

        for attempt in range(max_retries + 1):
            try:
                if self._trading_service:
                    success, message = self._trading_service.cancel_order(order_id)
                    if success:
                        logger.info(f"订单已撤销: {order_id}")
                        return
                    else:
                        logger.warning(f"撤销订单失败: {order_id}, 原因: {message} (尝试 {attempt + 1}/{max_retries + 1})")
                        last_error = RuntimeError(f"撤销订单失败: {message}")
                        if attempt < max_retries:
                            time.sleep(0.5)
                            continue
                        raise last_error
                else:
                    logger.warning(f"TradingService 不可用，无法撤销订单: {order_id}")
                    raise RuntimeError("TradingService 不可用")

            except RuntimeError:
                raise
            except Exception as e:
                logger.error(f"撤销订单失败: {str(e)} (尝试 {attempt + 1}/{max_retries + 1})")
                last_error = e
                if attempt < max_retries:
                    time.sleep(0.5)
                    continue
                raise
