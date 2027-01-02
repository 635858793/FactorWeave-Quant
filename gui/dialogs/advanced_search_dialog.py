"""
高级搜索对话框

提供完整的多维度股票筛选功能，完全按照原版main_legacy.py实现。
"""

from loguru import logger
from typing import Dict, Any, List, Optional
from datetime import datetime

from PyQt5.QtWidgets import (
    QVBoxLayout, QHBoxLayout, QLabel, QLineEdit,
    QPushButton, QComboBox, QSpinBox, QDoubleSpinBox,
    QGroupBox, QGridLayout, QCheckBox, QTableWidget,
    QTableWidgetItem, QHeaderView, QFrame, QSplitter,
    QProgressBar, QMessageBox, QWidget
)
from PyQt5.QtCore import Qt, pyqtSignal, QThread
from PyQt5.QtGui import QFont

from .base_dialog import BaseDialog
from core.utils.user_error import show_user_error

logger = logger

_IDENTITY_KEYS213 = ('code', 'symbol', 'stock_code', 'ts_code', 'ticker')
_MAX_SEARCH_ROWS213 = 20000


def _clean_search_rows(rows):
    """搜索行全身份互核清洗:别名冲突/空码/坏行剔除计数,NaN 文本/
    数值字段归一 unknown/None 并计数,重复冲突剔除、相同去重。
    返回 (clean_rows, dropped_reasons list)。"""
    import math as _m213
    if rows is None:
        return [], ['missing_rows']
    if isinstance(rows, (str, bytes, dict)):
        rows = [rows]
    try:
        import itertools as _it213
        _items = list(_it213.islice(iter(rows), _MAX_SEARCH_ROWS213 + 1))
    except TypeError:
        return [], ['bad_container']
    dropped = []
    if len(_items) > _MAX_SEARCH_ROWS213:
        dropped.append('truncated')
        _items = _items[:_MAX_SEARCH_ROWS213]
    clean, seen = [], {}
    for _item in _items:
        if isinstance(_item, str):
            _item = {'code': _item}
        if not isinstance(_item, dict):
            # 对象行取身份/展示属性
            if any(hasattr(_item, k) for k in _IDENTITY_KEYS213):
                _item = {k: getattr(_item, k, None) for k in
                         _IDENTITY_KEYS213 + ('name', 'market', 'industry',
                                              'price', 'market_cap', 'volume',
                                              'turnover_rate')}
            else:
                dropped.append('bad_row'); continue
        _id_vals = []
        for _k in _IDENTITY_KEYS213:
            _v = _item.get(_k)
            if _v is None:
                continue
            if isinstance(_v, float) and _m213.isnan(_v):
                dropped.append('nan_identity'); _id_vals = None; break
            if isinstance(_v, str) and _v.strip().lower() in (
                    '', 'nan', 'none', 'null', '<na>'):
                continue
            _id_vals.append(_v)
        if _id_vals is None:
            continue
        if not _id_vals or any(not isinstance(v, str) or not v.strip()
                               for v in _id_vals):
            dropped.append('missing_or_bad_code'); continue
        try:
            from core.symbol_identity import identity_conflict as _ic213
            if _ic213(_id_vals):
                dropped.append('identity_conflict'); continue
        except Exception:
            dropped.append('identity_conflict'); continue
        _code = next(str(_item[k]).strip() for k in _IDENTITY_KEYS213
                     if isinstance(_item.get(k), str) and _item[k].strip())
        def _text(_k, _default):
            _v = _item.get(_k)
            if _v is None or (isinstance(_v, float) and _m213.isnan(_v)) \
                    or not isinstance(_v, str) or not _v.strip() \
                    or _v.strip().lower() in ('nan', 'none', 'null', '<na>'):
                if _v is not None and _v != '':
                    dropped.append(f'invalid_{_k}')
                return _default
            return _v.strip()
        _row = {'code': _code,
                'name': _text('name', _code),
                'market': _text('market', '未知'),
                'industry': _text('industry', '未知')}
        for _k in ('price', 'market_cap', 'volume', 'turnover_rate'):
            _v = _item.get(_k)
            if _v is None:
                _row[_k] = None
            elif isinstance(_v, bool) or not isinstance(_v, (int, float)) \
                    or not _m213.isfinite(_v) or _v < 0:
                dropped.append(f'invalid_{_k}')
                _row[_k] = None
            else:
                _row[_k] = float(_v)
        try:
            from core.symbol_identity import parse_symbol as _ps213
            _mkt, _bare = _ps213(_code)
            if _mkt is None and len(_bare) == 6 and _bare.isdigit():
                try:
                    from core.quant_rules import infer_market as _infer213
                    _mkt = _infer213(_bare)
                except Exception:
                    _mkt = None
            _key = f'{_bare}.{_mkt}' if _mkt else (_bare or _code.upper())
        except Exception:
            _key = _code.upper()
        _prev = seen.get(_key)
        if _prev is not None:
            dropped.append('duplicate' if _prev == _row
                           else 'duplicate_conflict')
            continue
        seen[_key] = _row
        clean.append(_row)
    return clean, dropped


def _dropped_disclosure213(dropped):
    if not dropped:
        return None
    from collections import Counter as _C213
    _counts = ','.join(f'{k}={v}' for k, v in sorted(_C213(dropped).items()))
    return f'剔除/归一{len(dropped)}项({ _counts })，结果为部分数据'


class SearchWorker(QThread):
    """搜索工作线程"""

    search_completed = pyqtSignal(list)
    search_error = pyqtSignal(str)
    search_progress = pyqtSignal(int)

    def __init__(self, search_params: Dict[str, Any]):
        super().__init__()
        self.search_params = search_params
        self.partial_disclosure = None  # partial/degraded/字段缺失披露,不冒充完整搜索

    def run(self):
        """执行搜索"""
        self.partial_disclosure = None  # 复用 worker 不串旧披露
        self._unevaluated_count = 0
        try:
            import time

            results = []

            try:
                from core.containers import get_service_container
                from core.services.unified_data_manager import UnifiedDataManager
                container = get_service_container()
                if container and container.is_registered(UnifiedDataManager):
                    data_manager = container.resolve(UnifiedDataManager)
                    stock_df = data_manager.get_stock_list()
                    _attrs = getattr(stock_df, 'attrs', {}) or {}
                    if _attrs.get('error'):
                        self.search_error.emit(f"股票池获取失败: {_attrs['error']}")
                        return
                    from core.bool_parsing import strict_bool as _sb_as
                    _partial_flags = [k for k in ('degraded', 'partial', 'stale') if _sb_as(_attrs.get(k))]
                    if str(_attrs.get('status') or '').strip().lower() in ('degraded', 'partial', 'stale'):
                        _partial_flags.append(str(_attrs['status']).lower())
                    if _partial_flags:
                        self.partial_disclosure = f"股票池{'/'.join(sorted(set(_partial_flags)))}，结果为部分数据非完整搜索"
                    if stock_df is None:
                        stocks = []
                    elif hasattr(stock_df, 'to_dict') and hasattr(stock_df, 'empty'):
                        stocks = (stock_df.head(_MAX_SEARCH_ROWS213 + 1).to_dict('records')
                                  if not stock_df.empty else [])
                    else:
                        stocks = stock_df
                else:
                    self.search_error.emit("数据管理器未注册,无法搜索")
                    return
            except Exception as e:
                logger.warning(f"数据管理器不可用: {e}")
                self.search_error.emit(f"数据管理器不可用: {e}")
                return
            # 全身份互核清洗:别名冲突/空码/NaN 剔除并 partial 披露
            stocks, _dropped213 = _clean_search_rows(stocks)
            self.dropped_reasons = _dropped213
            _drop_msg = _dropped_disclosure213(_dropped213)
            if _drop_msg:
                self.partial_disclosure = (
                    f"{self.partial_disclosure}；{_drop_msg}"
                    if self.partial_disclosure else _drop_msg)
            total_stocks = len(stocks) if stocks else 0
            if total_stocks == 0:
                self.search_error.emit("股票池为空或全为坏行(源失败或未导入),不是无命中")
                return

            for i, stock in enumerate(stocks):
                if i % 10 == 0:
                    progress = int((i + 1) / total_stocks * 100)
                    self.search_progress.emit(progress)
                if self._matches_criteria(stock):
                    results.append(stock)
            _uneval = getattr(self, '_unevaluated_count', 0)
            if _uneval:
                _msg = f"{_uneval}只股票因筛选字段缺失/非法未评估已排除"
                self.partial_disclosure = f"{self.partial_disclosure}；{_msg}" if self.partial_disclosure else _msg
            self.search_completed.emit(results)

        except Exception as e:
            logger.error(f"Search failed: {e}")
            self.search_error.emit(str(e))

    def _matches_criteria(self, stock: Dict[str, Any]) -> bool:
        """检查股票是否符合搜索条件;筛选字段缺失计未评估披露。"""
        try:
            params = self.search_params
            for _pk, _sk in (('price_min','price'),('price_max','price'),
                             ('market_cap_min','market_cap'),('market_cap_max','market_cap'),
                             ('volume_min','volume'),('volume_max','volume'),
                             ('turnover_min','turnover_rate'),('turnover_max','turnover_rate')):
                if params.get(_pk) is not None:
                    _b = params.get(_pk)
                    if isinstance(_b, bool) or not isinstance(_b, (int, float)) or _b != _b or abs(_b) == float('inf'):
                        self._unevaluated_count = getattr(self, '_unevaluated_count', 0) + 1
                        return False
                    _v = stock.get(_sk)
                    if isinstance(_v, bool) or not isinstance(_v, (int, float)) or _v != _v or abs(_v) == float('inf'):
                        self._unevaluated_count = getattr(self, '_unevaluated_count', 0) + 1
                        return False

            # 股票代码筛选
            if params.get('code') and params['code'] not in stock['code']:
                return False

            # 股票名称筛选
            if params.get('name') and params['name'] not in stock['name']:
                return False

            # 市场分类筛选
            if params.get('market') and params['market'] != '全部' and params['market'] != stock['market']:
                return False

            # 行业分类筛选
            if params.get('industry') and params['industry'] != '全部' and params['industry'] != stock['industry']:
                return False

            # 价格范围筛选
            if params.get('price_min') is not None and (stock['price'] is None or stock['price'] != stock['price'] or abs(stock['price'])==float('inf') or stock['price'] < params['price_min']):
                return False
            if params.get('price_max') is not None and (stock['price'] is None or stock['price'] != stock['price'] or abs(stock['price'])==float('inf') or stock['price'] > params['price_max']):
                return False

            # 市值范围筛选
            if params.get('market_cap_min') is not None and (stock['market_cap'] is None or stock['market_cap'] != stock['market_cap'] or abs(stock['market_cap'])==float('inf') or stock['market_cap'] < params['market_cap_min']):
                return False
            if params.get('market_cap_max') is not None and (stock['market_cap'] is None or stock['market_cap'] != stock['market_cap'] or abs(stock['market_cap'])==float('inf') or stock['market_cap'] > params['market_cap_max']):
                return False

            # 成交量范围筛选
            if params.get('volume_min') is not None and (stock['volume'] is None or stock['volume'] != stock['volume'] or abs(stock['volume'])==float('inf') or stock['volume'] < params['volume_min']):
                return False
            if params.get('volume_max') is not None and (stock['volume'] is None or stock['volume'] != stock['volume'] or abs(stock['volume'])==float('inf') or stock['volume'] > params['volume_max']):
                return False

            # 换手率范围筛选
            if params.get('turnover_min') is not None and (stock['turnover_rate'] is None or stock['turnover_rate'] != stock['turnover_rate'] or abs(stock['turnover_rate'])==float('inf') or stock['turnover_rate'] < params['turnover_min']):
                return False
            if params.get('turnover_max') is not None and (stock['turnover_rate'] is None or stock['turnover_rate'] != stock['turnover_rate'] or abs(stock['turnover_rate'])==float('inf') or stock['turnover_rate'] > params['turnover_max']):
                return False

            return True

        except Exception as e:
            logger.error(f"Failed to match criteria: {e}")
            return False


class AdvancedSearchDialog(BaseDialog):
    """高级搜索对话框"""

    # 定义信号
    search_completed = pyqtSignal(list)  # 搜索完成信号

    def __init__(self, parent=None, stock_service=None):
        """
        初始化高级搜索对话框

        Args:
            parent: 父窗口
            stock_service: 股票服务（可选，用于真实搜索）
        """
        self.search_worker = None
        self._search_generation = 0
        self.stock_service = stock_service

        super().__init__(
            parent,
            title="高级搜索",
            min_size=(800, 600),
            size=(900, 700),
            settings_key="AdvancedSearchDialog"
        )

        self._init_ui()
        self._init_data()

    def _init_ui(self):
        """初始化UI"""
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(10)

        # 创建分割器
        splitter = QSplitter(Qt.Horizontal)
        layout.addWidget(splitter)

        # 左侧：搜索条件面板
        search_panel = self._create_search_panel()
        splitter.addWidget(search_panel)

        # 右侧：搜索结果面板
        result_panel = self._create_result_panel()
        splitter.addWidget(result_panel)

        # 设置分割器比例
        splitter.setSizes([400, 500])

        # 按钮栏
        button_layout = QHBoxLayout()
        layout.addLayout(button_layout)

        # 搜索按钮
        search_btn = QPushButton("开始搜索")
        search_btn.setStyleSheet("""
            QPushButton {
                background-color: #007bff;
                color: white;
                border: none;
                padding: 8px 16px;
                border-radius: 4px;
                font-weight: bold;
            }
            QPushButton:hover {
                background-color: #0056b3;
            }
        """)
        search_btn.clicked.connect(self._start_search)
        button_layout.addWidget(search_btn)

        # 重置按钮
        reset_btn = QPushButton("重置条件")
        reset_btn.clicked.connect(self._reset_conditions)
        button_layout.addWidget(reset_btn)

        button_layout.addStretch()

        # 关闭按钮
        close_btn = QPushButton("关闭")
        close_btn.clicked.connect(self.accept)
        button_layout.addWidget(close_btn)

        # 进度条
        self.progress_bar = QProgressBar()
        self.progress_bar.setVisible(False)
        layout.addWidget(self.progress_bar)

    def _create_search_panel(self) -> QWidget:
        """创建搜索条件面板"""
        panel = QFrame()
        panel.setFrameStyle(QFrame.StyledPanel)
        layout = QVBoxLayout(panel)

        # 基础条件组
        basic_group = QGroupBox("基础条件")
        basic_layout = QGridLayout(basic_group)

        # 资产类型
        basic_layout.addWidget(QLabel("资产类型:"), 0, 0)
        self.asset_type_combo = QComboBox()
        from core.plugin_types import AssetType
        self.asset_type_combo.addItems([
            "A股", "B股", "H股", "美股", "港股",
            "期货", "期权", "权证", "加密货币", "外汇",
            "债券", "商品", "指数", "基金"
        ])
        self.asset_type_combo.setCurrentIndex(0)
        basic_layout.addWidget(self.asset_type_combo, 0, 1)

        # 股票代码
        basic_layout.addWidget(QLabel("股票代码:"), 1, 0)
        self.code_edit = QLineEdit()
        self.code_edit.setPlaceholderText("如: 000001")
        basic_layout.addWidget(self.code_edit, 1, 1)

        # 股票名称
        basic_layout.addWidget(QLabel("股票名称:"), 2, 0)
        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText("如: 平安银行")
        basic_layout.addWidget(self.name_edit, 2, 1)

        # 市场分类
        basic_layout.addWidget(QLabel("市场分类:"), 3, 0)
        self.market_combo = QComboBox()
        self.market_combo.addItems([
            "全部", "沪市主板", "深市主板", "创业板", "科创板", "北交所"
        ])
        self.market_combo.setCurrentIndex(0)
        basic_layout.addWidget(self.market_combo, 3, 1)

        # 行业分类
        basic_layout.addWidget(QLabel("行业分类:"), 4, 0)
        self.industry_combo = QComboBox()
        self.industry_combo.addItems([
            "全部","电子信息", "制造业", "金融业", "房地产", "医药生物",
            "化工", "机械设备", "电力设备", "食品饮料", "交通运输"
        ])
        basic_layout.addWidget(self.industry_combo, 4, 1)

        layout.addWidget(basic_group)

        # 价格范围组
        price_group = QGroupBox("价格范围")
        price_layout = QGridLayout(price_group)

        price_layout.addWidget(QLabel("最低价格:"), 0, 0)
        self.price_min_spin = QDoubleSpinBox()
        self.price_min_spin.setRange(0, 999999)
        self.price_min_spin.setDecimals(2)
        self.price_min_spin.setSuffix("元")
        price_layout.addWidget(self.price_min_spin, 0, 1)

        price_layout.addWidget(QLabel("最高价格:"), 0, 2)
        self.price_max_spin = QDoubleSpinBox()
        self.price_max_spin.setRange(0, 999999)
        self.price_max_spin.setDecimals(2)
        self.price_max_spin.setSuffix("元")
        self.price_max_spin.setValue(999999)
        price_layout.addWidget(self.price_max_spin, 0, 3)

        layout.addWidget(price_group)

        # 市值范围组
        market_cap_group = QGroupBox("市值范围")
        market_cap_layout = QGridLayout(market_cap_group)

        market_cap_layout.addWidget(QLabel("最小市值:"), 0, 0)
        self.market_cap_min_spin = QSpinBox()
        self.market_cap_min_spin.setRange(0, 999999)
        self.market_cap_min_spin.setSuffix("亿元")
        market_cap_layout.addWidget(self.market_cap_min_spin, 0, 1)

        market_cap_layout.addWidget(QLabel("最大市值:"), 0, 2)
        self.market_cap_max_spin = QSpinBox()
        self.market_cap_max_spin.setRange(0, 999999)
        self.market_cap_max_spin.setSuffix("亿元")
        self.market_cap_max_spin.setValue(999999)
        market_cap_layout.addWidget(self.market_cap_max_spin, 0, 3)

        layout.addWidget(market_cap_group)

        # 成交量范围组
        volume_group = QGroupBox("成交量范围")
        volume_layout = QGridLayout(volume_group)

        volume_layout.addWidget(QLabel("最小成交量:"), 0, 0)
        self.volume_min_spin = QSpinBox()
        self.volume_min_spin.setRange(0, 999999999)
        self.volume_min_spin.setSuffix("手")
        volume_layout.addWidget(self.volume_min_spin, 0, 1)

        volume_layout.addWidget(QLabel("最大成交量:"), 0, 2)
        self.volume_max_spin = QSpinBox()
        self.volume_max_spin.setRange(0, 999999999)
        self.volume_max_spin.setSuffix("手")
        self.volume_max_spin.setValue(999999999)
        volume_layout.addWidget(self.volume_max_spin, 0, 3)

        layout.addWidget(volume_group)

        # 换手率范围组
        turnover_group = QGroupBox("换手率范围")
        turnover_layout = QGridLayout(turnover_group)

        turnover_layout.addWidget(QLabel("最小换手率:"), 0, 0)
        self.turnover_min_spin = QDoubleSpinBox()
        self.turnover_min_spin.setRange(0, 100)
        self.turnover_min_spin.setDecimals(2)
        self.turnover_min_spin.setSuffix("%")
        turnover_layout.addWidget(self.turnover_min_spin, 0, 1)

        turnover_layout.addWidget(QLabel("最大换手率:"), 0, 2)
        self.turnover_max_spin = QDoubleSpinBox()
        self.turnover_max_spin.setRange(0, 100)
        self.turnover_max_spin.setDecimals(2)
        self.turnover_max_spin.setSuffix("%")
        self.turnover_max_spin.setValue(100)
        turnover_layout.addWidget(self.turnover_max_spin, 0, 3)

        layout.addWidget(turnover_group)

        layout.addStretch()
        return panel

    def _create_result_panel(self) -> QWidget:
        """创建搜索结果面板"""
        panel = QFrame()
        panel.setFrameStyle(QFrame.StyledPanel)
        layout = QVBoxLayout(panel)

        # 结果标题
        result_title = QLabel("搜索结果")
        result_title.setStyleSheet(
            "font-size: 14px; font-weight: bold; padding: 5px;")
        layout.addWidget(result_title)

        # 结果表格
        self.result_table = QTableWidget()
        self.result_table.setColumnCount(8)
        self.result_table.setHorizontalHeaderLabels([
            "股票代码", "股票名称", "市场", "行业", "价格", "市值(亿)", "成交量(手)", "换手率(%)"
        ])

        # 设置表格样式
        self.result_table.setAlternatingRowColors(True)
        self.result_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.result_table.setStyleSheet("""
            QTableWidget {
                gridline-color: #bdc3c7;
                background-color: white;
            }
            QTableWidget::item {
                padding: 8px;
            }
            QHeaderView::section {
                background-color: #34495e;
                color: white;
                padding: 10px;
                font-weight: bold;
            }
        """)

        # 调整列宽
        header = self.result_table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.Stretch)  # 股票名称列自适应

        layout.addWidget(self.result_table)

        # 结果统计
        self.result_label = QLabel("共找到 0 只股票")
        self.result_label.setStyleSheet(
            "color: #6c757d; font-size: 12px; padding: 5px;")
        layout.addWidget(self.result_label)

        return panel

    def _init_data(self):
        """初始化数据"""
        # 这里可以加载初始数据，如行业分类等
        pass

    def _start_search(self):
        """开始搜索"""
        try:
            # 收集搜索参数
            search_params = {
                'asset_type': self.asset_type_combo.currentText(),
                'code': self.code_edit.text().strip(),
                'name': self.name_edit.text().strip(),
                'market': self.market_combo.currentText(),
                'industry': self.industry_combo.currentText(),
                'price_min': self.price_min_spin.value() if self.price_min_spin.value() > 0 else None,
                'price_max': self.price_max_spin.value() if self.price_max_spin.value() < 999999 else None,
                'market_cap_min': self.market_cap_min_spin.value() * 100000000 if self.market_cap_min_spin.value() > 0 else None,
                'market_cap_max': self.market_cap_max_spin.value() * 100000000 if self.market_cap_max_spin.value() < 999999 else None,
                'volume_min': self.volume_min_spin.value() if self.volume_min_spin.value() > 0 else None,
                'volume_max': self.volume_max_spin.value() if self.volume_max_spin.value() < 999999999 else None,
                'turnover_min': self.turnover_min_spin.value() if self.turnover_min_spin.value() > 0 else None,
                'turnover_max': self.turnover_max_spin.value() if self.turnover_max_spin.value() < 100 else None,
            }

            # 新搜索先清旧 worker/披露,旧结果不得串到本次
            self._search_generation = getattr(self, '_search_generation', 0) + 1
            _old = getattr(self, 'search_worker', None)
            if _old is not None:
                try:
                    _old.search_completed.disconnect()
                    _old.search_error.disconnect()
                    _old.search_progress.disconnect()
                except Exception:
                    pass
            self.search_worker = None
            # 显示进度条
            self.progress_bar.setVisible(True)
            self.progress_bar.setValue(0)

            # 清空结果表格
            self.result_table.setRowCount(0)
            self.result_label.setText("正在搜索...")

            # 如果有 stock_service，使用真实搜索
            if self.stock_service:
                self._perform_real_search(search_params)
            else:
                # 否则使用模拟搜索
                self._perform_mock_search(search_params)

        except Exception as e:
            logger.error(f"Failed to start search: {e}")
            show_user_error(self, "搜索错误", e, context='启动搜索失败:', level='critical')

    def _perform_real_search(self, search_params: Dict[str, Any]):
        """执行真实搜索"""
        try:
            # 参数映射：将对话框参数转换为 stock_service 期望的参数
            # None=不限,显式 0 必须保留(0 or 默认值会把上限 0 改写成不限)
            def _bound(v, default):
                return default if v is None else v
            conditions = {
                'code': search_params.get('code'),
                'name': search_params.get('name'),
                'market': search_params.get('market'),
                'industry': search_params.get('industry'),
                'min_price': _bound(search_params.get('price_min'), 0),
                'max_price': _bound(search_params.get('price_max'), float('inf')),
                'min_cap': _bound(search_params.get('market_cap_min'), 0),
                'max_cap': search_params.get('market_cap_max'),
                'min_volume': _bound(search_params.get('volume_min'), 0),
                'max_volume': search_params.get('volume_max'),
                'min_turnover': _bound(search_params.get('turnover_min'), 0),
                'max_turnover': _bound(search_params.get('turnover_max'), float('inf')),
            }

            # 执行搜索
            results = self.stock_service.perform_advanced_search(conditions)

            # 源失败/partial 不得报「共找到 N 只」冒充无命中/完整结果
            _err = getattr(self.stock_service, 'last_advanced_search_error', None)
            if _err and not results:
                self._on_search_error(str(_err))
                return
            self.progress_bar.setValue(100)
            self._on_search_completed(results, partial_disclosure=None)
            if _err:
                self.result_label.setText(
                    f"共找到 {len(results)} 只股票（部分数据缺失: {_err}）")

        except Exception as e:
            logger.error(f"Real search failed: {e}")
            self._on_search_error(str(e))

    def _perform_mock_search(self, search_params: Dict[str, Any]):
        """执行模拟搜索"""
        _gen = getattr(self, '_search_generation', 0)
        _worker = SearchWorker(search_params)
        self.search_worker = _worker
        # 披露/结果绑定本次 worker+代次,旧 worker 迟到信号直接丢弃
        _worker.search_completed.connect(
            lambda results, w=_worker, g=_gen: self._on_search_completed(
                results, generation=g,
                partial_disclosure=w.partial_disclosure))
        _worker.search_error.connect(
            lambda msg, g=_gen: self._on_search_error(msg, generation=g))
        _worker.search_progress.connect(
            lambda v, g=_gen: self._on_search_progress(v)
            if g == getattr(self, '_search_generation', 0) else None)
        _worker.start()

    def _on_search_progress(self, progress: int):
        """更新搜索进度"""
        self.progress_bar.setValue(progress)

    def _on_search_completed(self, results: List[Dict[str, Any]],
                             generation=None, partial_disclosure=None):
        """搜索完成处理"""
        if generation is not None and generation != getattr(
                self, '_search_generation', 0):
            return  # 旧搜索迟到结果不覆盖本次
        try:
            # 隐藏进度条
            self.progress_bar.setVisible(False)
            # 服务结果同样全互核清洗,坏行/NaN 不进表格冒充命中
            results, _dropped213 = _clean_search_rows(results)
            _drop_msg = _dropped_disclosure213(_dropped213)
            if _drop_msg:
                partial_disclosure = (
                    f"{partial_disclosure}；{_drop_msg}"
                    if partial_disclosure else _drop_msg)
            self.last_search_dropped_reasons = _dropped213
            # 更新结果表格
            self.result_table.setRowCount(len(results))
            for i, stock in enumerate(results):
                self.result_table.setItem(
                    i, 0, QTableWidgetItem(stock['code']))
                self.result_table.setItem(
                    i, 1, QTableWidgetItem(stock['name']))
                self.result_table.setItem(
                    i, 2, QTableWidgetItem(stock['market']))
                self.result_table.setItem(
                    i, 3, QTableWidgetItem(stock['industry']))
                _f = lambda v, fmt: format(v, fmt) if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and abs(v) != float('inf') else "N/A"
                self.result_table.setItem(i, 4, QTableWidgetItem(_f(stock.get('price'), '.2f')))
                _mc = stock.get('market_cap')
                self.result_table.setItem(i, 5, QTableWidgetItem(
                    f"{_mc/100000000:.2f}" if isinstance(_mc, (int, float)) and not isinstance(_mc, bool) and _mc == _mc and abs(_mc) != float('inf') else "N/A"))
                self.result_table.setItem(i, 6, QTableWidgetItem(_f(stock.get('volume'), ',')))
                self.result_table.setItem(i, 7, QTableWidgetItem(_f(stock.get('turnover_rate'), '.2f')))

            _partial = partial_disclosure
            self.result_label.setText(
                f"共找到 {len(results)} 只股票" + (f"（部分结果：{_partial}）" if _partial else ""))

            # 发出搜索完成信号
            self.search_completed.emit(results)

        except Exception as e:
            logger.error(f"Failed to process search results: {e}")
            show_user_error(self, "结果处理错误", e, context='处理搜索结果失败:', level='critical')

    def _on_search_error(self, error_msg: str, generation=None):
        """搜索错误处理"""
        if generation is not None and generation != getattr(
                self, '_search_generation', 0):
            return
        # 隐藏进度条
        self.progress_bar.setVisible(False)

        # 显示错误信息
        self.result_label.setText("搜索失败")
        show_user_error(self, "搜索错误", error_msg, context='搜索失败:')

    def _reset_conditions(self):
        """重置搜索条件"""
        try:
            self.code_edit.clear()
            self.name_edit.clear()
            self.asset_type_combo.setCurrentIndex(0)
            self.market_combo.setCurrentIndex(0)
            self.industry_combo.setCurrentIndex(0)
            self.price_min_spin.setValue(0)
            self.price_max_spin.setValue(999999)
            self.market_cap_min_spin.setValue(0)
            self.market_cap_max_spin.setValue(999999)
            self.volume_min_spin.setValue(0)
            self.volume_max_spin.setValue(999999999)
            self.turnover_min_spin.setValue(0)
            self.turnover_max_spin.setValue(100)

            # 清空结果
            self.result_table.setRowCount(0)
            self.result_label.setText("共找到 0 只股票")

        except Exception as e:
            logger.error(f"Failed to reset conditions: {e}")

    def closeEvent(self, event):
        """关闭事件处理"""
        try:
            # 停止搜索线程
            if self.search_worker and self.search_worker.isRunning():
                self.search_worker.quit()
                self.search_worker.wait()

            super().closeEvent(event)
            event.accept()
        except Exception as e:
            logger.error(f"Failed to close dialog: {e}")
            super().closeEvent(event)
            event.accept()
