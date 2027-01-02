from loguru import logger
import pandas as pd
import time
import threading
import traceback
from PyQt5.QtWidgets import (QListWidgetItem, QTableWidgetItem, QDialog,
                             QMessageBox, QFileDialog)
from PyQt5.QtCore import Qt, QTimer
from concurrent.futures import ThreadPoolExecutor, as_completed

# 导入模式管理框架
from core.trading.trading_mode import ModeContext
from backtest.unified_backtest_engine import UnifiedBacktestEngine
from core.services.stock_service import StockService
from core.services.strategy_service import StrategyService
from core.utils.user_error import show_user_error
from core.cache_freshness import is_fresh_ts

class EnhancedBatchAnalysisMixin:
    """增强版批量分析功能混入类"""

    def _post_to_ui(self, fn, generation=None):
        """Queue fn for the GUI thread. QTimer.singleShot from a plain
        threading.Thread never fires (no Qt event loop there), which
        lost progress/finished callbacks and left the UI 'running'."""
        q = getattr(self, '_batch_ui_queue', None)
        if q is None:
            q = self._batch_ui_queue = []
            self._batch_ui_lock = threading.Lock()
        if generation is not None:
            _fn = fn
            def fn(_fn=_fn, _gen=generation):
                # 旧批次回调不得写新批次 UI(停止后立刻重开时串批)
                if getattr(self, '_batch_generation', None) == _gen:
                    _fn()
        with self._batch_ui_lock:
            q.append(fn)

    def _drain_batch_ui_queue(self):
        q = getattr(self, '_batch_ui_queue', [])
        with self._batch_ui_lock:
            items, q[:] = list(q), []
        for fn in items:
            try:
                fn()
            except Exception:
                logger.exception("批量分析UI回调失败")
        if not getattr(self, '_batch_analysis_running', False) and not q:
            t = getattr(self, '_batch_ui_timer', None)
            if t is not None:
                t.stop()

    def _load_default_batch_stocks(self):
        """从数据库加载真实股票列表到表格（多列网格形式）"""
        try:
            self.batch_stock_list.setRowCount(0)
            
            from core.containers import get_service_container
            container = get_service_container()
            stock_service = container.resolve(StockService)
            
            # 从数据库获取真实股票数据
            stock_list = stock_service.get_stock_list()
            
            if not stock_list or len(stock_list) == 0:
                logger.info("数据库中没有股票数据，股票列表为空")
                return
            
            # 限制加载数量（默认前 100 只）
            max_stocks = min(len(stock_list), 100)
            
            # 计算需要的行数（每行 10 只股票）
            columns_per_row = 10
            total_rows = (max_stocks + columns_per_row - 1) // columns_per_row
            
            self.batch_stock_list.setRowCount(total_rows)
            
            for i in range(max_stocks):
                stock = stock_list[i]
                row = i // columns_per_row
                col = i % columns_per_row
                
                # 创建单元格项，显示"代码 名称"
                stock_name = f"{stock.get('code', '')} {stock.get('name', '')}"
                item = QTableWidgetItem(stock_name)
                item.setData(Qt.UserRole, stock)
                item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
                item.setCheckState(Qt.Checked)
                item.setToolTip(f"{stock.get('code', '')} - {stock.get('name', '')}\n行业：{stock.get('industry', '')}")
                
                self.batch_stock_list.setItem(row, col, item)
            
            logger.info(f"已从数据库加载 {max_stocks} 只股票到批量分析列表（{total_rows}行 x {columns_per_row}列）")
            
        except Exception as e:
            logger.error(f"加载股票列表失败：{e}")
            logger.error(traceback.format_exc())

    def _on_batch_stock_selection_changed(self, selection_type):
        """股票选择方式改变"""
        if selection_type == "全部股票":
            self._batch_select_all_stocks()
        elif selection_type == "高级筛选条件":
            self._show_advanced_stock_filter()

    def _batch_select_all_stocks(self):
        """全选股票 (多列网格, 需遍历所有列, H3)"""
        for i in range(self.batch_stock_list.rowCount()):
            for col in range(self.batch_stock_list.columnCount()):
                check_item = self.batch_stock_list.item(i, col)
                if check_item:
                    check_item.setCheckState(Qt.Checked)

    def _batch_select_no_stocks(self):
        """全不选股票 (多列网格, 需遍历所有列, H3)"""
        for i in range(self.batch_stock_list.rowCount()):
            for col in range(self.batch_stock_list.columnCount()):
                check_item = self.batch_stock_list.item(i, col)
                if check_item:
                    check_item.setCheckState(Qt.Unchecked)

    def _batch_import_stock_list(self):
        """导入股票列表"""
        file_path, _ = QFileDialog.getOpenFileName(
            self, "导入股票列表", "", "CSV文件 (*.csv);;文本文件 (*.txt)"
        )
        if file_path:
            QMessageBox.information(
                self, "提示", f"股票列表导入功能开发中...\n文件: {file_path}")

    def _show_advanced_stock_filter(self):
        """显示高级股票筛选对话框"""
        try:
            from gui.dialogs.batch_filter_dialog import CompactAdvancedFilterDialog

            columns_config = {
                '股票代码': {'type': 'text', 'label': '代码'},
                '股票名称': {'type': 'text', 'label': '名称'},
                '市值': {'type': 'numeric', 'label': '市值'},
                '行业': {'type': 'selection', 'label': '行业', 'options': [
                    '银行', '房地产', '白酒', '科技', '医药', '新能源'
                ]},
                '涨跌幅': {'type': 'numeric', 'label': '涨跌幅%'},
            }

            dialog = CompactAdvancedFilterDialog(self, columns_config)
            dialog.filters_applied.connect(self._apply_stock_filters)

            if dialog.exec_() == QDialog.Accepted:
                filters = dialog.get_active_filters()
                if filters:
                    self._apply_stock_filters(filters)
                    self._add_batch_log(f"已应用 {len(filters)} 个股票筛选条件")
        except Exception as e:
            self._add_batch_log(f"高级筛选对话框打开失败: {str(e)}")

    def _apply_stock_filters(self, filters):
        """应用股票筛选条件"""
        self._add_batch_log(f"应用筛选条件：{filters}")

    def _load_default_batch_strategies(self):
        """从数据库加载真实策略列表到表格（多列网格形式）"""
        try:
            self.batch_strategy_list.setRowCount(0)
            
            from core.containers import get_service_container
            container = get_service_container()
            strategy_service = container.resolve(StrategyService)
            
            # 从数据库获取真实策略数据
            all_strategies = strategy_service.get_all_strategy_configs()
            
            if not all_strategies or len(all_strategies) == 0:
                logger.info("数据库中没有策略数据，策略列表为空")
                return
            
            # 限制加载数量（默认前 50 个）
            max_strategies = min(len(all_strategies), 50)
            
            # 计算需要的行数（每行 5 个策略）
            columns_per_row = 5
            total_rows = (max_strategies + columns_per_row - 1) // columns_per_row
            
            self.batch_strategy_list.setRowCount(total_rows)
            
            for i in range(max_strategies):
                strategy_config = all_strategies[i]
                row = i // columns_per_row
                col = i % columns_per_row
                
                # 创建单元格项，显示策略名称
                strategy_name = strategy_config.metadata.get('name', strategy_config.strategy_id)
                item = QTableWidgetItem(strategy_name)
                item.setData(Qt.UserRole, strategy_config)
                item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
                item.setCheckState(Qt.Checked)
                
                # 添加 tooltip 显示详细信息
                plugin_type = strategy_config.plugin_type
                author = strategy_config.metadata.get('author', '系统')
                version = strategy_config.metadata.get('version', '1.0.0')
                item.setToolTip(f"策略：{strategy_name}\n类型：{plugin_type}\n作者：{author}\n版本：{version}")
                
                self.batch_strategy_list.setItem(row, col, item)
            
            logger.info(f"已从数据库加载 {max_strategies} 个策略到批量分析列表（{total_rows}行 x {columns_per_row}列）")
            
        except Exception as e:
            logger.error(f"加载策略列表失败：{e}")
            logger.error(traceback.format_exc())

    def start_enhanced_batch_analysis(self):
        """开始增强版批量分析"""
        try:
            # 从股票列表表格获取选中的股票
            selected_stocks = []
            for row in range(self.batch_stock_list.rowCount()):
                for col in range(self.batch_stock_list.columnCount()):
                    item = self.batch_stock_list.item(row, col)
                    if item and item.checkState() == Qt.Checked:
                        stock_data = item.data(Qt.UserRole)
                        if stock_data:
                            selected_stocks.append(stock_data)

            if not selected_stocks:
                QMessageBox.warning(self, "警告", "请至少选择一只股票")
                return False

            # 从策略列表表格获取选中的策略
            selected_strategies = []
            for row in range(self.batch_strategy_list.rowCount()):
                for col in range(self.batch_strategy_list.columnCount()):
                    item = self.batch_strategy_list.item(row, col)
                    if item and item.checkState() == Qt.Checked:
                        strategy_data = item.data(Qt.UserRole)
                        if strategy_data:
                            selected_strategies.append(strategy_data)

            if not selected_strategies:
                QMessageBox.warning(self, "警告", "请至少选择一个策略")
                return False

            self.enhanced_batch_analysis_config = {
                'stocks': selected_stocks,
                'strategies': selected_strategies,
                'start_date': self.batch_start_date.date().toString("yyyy-MM-dd"),
                'end_date': self.batch_end_date.date().toString("yyyy-MM-dd"),
                'initial_capital': self.batch_initial_capital_spin.value(),
                'commission': self.batch_commission_spin.value() / 1000,
                'slippage': self.batch_slippage_spin.value() / 1000
            }

            self.batch_start_btn.setEnabled(False)
            self.batch_stop_btn.setEnabled(True)
            self.batch_overall_progress.setValue(0)

            total_tasks = len(selected_stocks) * len(selected_strategies)
            self.batch_total_tasks_label.setText(str(total_tasks))
            self.batch_completed_tasks_label.setText("0")
            self.batch_remaining_tasks_label.setText(str(total_tasks))

            self.enhanced_batch_results.clear()
            self.batch_results_table.setRowCount(0)
            self.batch_tasks_table.setRowCount(0)

            self.batch_tabs.setCurrentIndex(1)
            self._run_enhanced_batch_analysis()
            self._add_batch_log("开始批量分析...")
            return True

        except Exception as e:
            show_user_error(self, "错误", e, context='启动分析失败:', level='critical')
            self._reset_batch_ui_state()
            return False

    def _run_enhanced_batch_analysis(self):
        """运行增强版批量分析(generation 隔离:停止后重开,旧 worker
        的结果/计数/UI 回调/完成通知一律丢弃,不串入新批次)。"""
        generation = getattr(self, '_batch_generation', 0) + 1
        self._batch_generation = generation
        config = dict(getattr(self, 'enhanced_batch_analysis_config', {}) or {})

        def _current():
            return (getattr(self, '_batch_generation', None) == generation
                    and getattr(self, '_batch_analysis_running', False))

        def batch_analysis_worker():
            try:
                stocks = config.get('stocks', [])
                strategies = config.get('strategies', [])
                total_tasks = len(stocks) * len(strategies)
                completed_tasks = 0
                max_workers = getattr(self, '_batch_parallel_workers', 4)
                with ThreadPoolExecutor(max_workers=max_workers) as executor:
                    task_futures = {}
                    for stock in stocks:
                        for strategy in strategies:
                            future = executor.submit(
                                self._run_real_backtest_analysis_safe,
                                stock, strategy)
                            task_futures[future] = (stock, strategy)
                    for future in as_completed(task_futures):
                        stock, strategy = task_futures[future]
                        if not _current():
                            future.cancel()
                            continue
                        try:
                            result = future.result()
                            if not _current():
                                continue
                            if result:
                                with self._batch_results_lock:
                                    if not _current():
                                        continue
                                    self.enhanced_batch_results.append(result)
                                if result.get('error') or result.get('data_unavailable'):
                                    self._batch_failed_count = getattr(self, '_batch_failed_count', 0) + 1
                                self._schedule_ui_update(
                                    result, completed_tasks, total_tasks,
                                    stock, strategy, generation=generation)
                            else:
                                self._batch_failed_count = getattr(self, '_batch_failed_count', 0) + 1
                            completed_tasks += 1
                            if total_tasks and self._should_update_ui():
                                progress = int(completed_tasks / total_tasks * 100)
                                self._post_to_ui(
                                    lambda p=progress: self._update_batch_progress(p),
                                    generation=generation)
                        except Exception as e:
                            if not _current():
                                continue
                            self._batch_failed_count = getattr(self, '_batch_failed_count', 0) + 1
                            self._post_to_ui(
                                lambda es=e, sc=stock, st=strategy: self._add_batch_log(
                                    f"分析失败: {sc['code']} - {st}: {str(es)}"),
                                generation=generation)
                self._post_to_ui(
                    lambda: self._on_enhanced_batch_analysis_finished(generation),
                    generation=generation)
            except Exception as e:
                def _err(es=str(e)):
                    self._batch_analysis_running = False
                    self._add_batch_log(f"批量分析错误: {es}")
                    self._reset_batch_ui_state()
                self._post_to_ui(_err, generation=generation)

        self._batch_analysis_running = True
        self._batch_failed_count = 0
        self._batch_cancelled_count = 0
        if not hasattr(self, '_batch_results_lock'):
            self._batch_results_lock = threading.Lock()
        if getattr(self, '_batch_ui_queue', None) is None:
            self._batch_ui_queue = []
            self._batch_ui_lock = threading.Lock()
        _old_timer = getattr(self, '_batch_ui_timer', None)
        if _old_timer is not None:
            try:
                _old_timer.stop()
            except Exception:
                pass
        try:
            self._batch_ui_timer = QTimer(self)
            self._batch_ui_timer.timeout.connect(self._drain_batch_ui_queue)
            self._batch_ui_timer.start(100)
        except Exception:
            self._batch_ui_timer = None
        self.enhanced_batch_worker = threading.Thread(
            target=batch_analysis_worker, daemon=True)
        self.enhanced_batch_worker.start()
        return generation

    def _get_backtest_engine(self):
        """Per-thread engine: a shared engine's self.trades/state was
        overwritten by parallel batch workers."""
        local = getattr(self, '_batch_engine_local', None)
        if local is None:
            local = self._batch_engine_local = threading.local()
        if getattr(local, 'engine', None) is None:
            from backtest.unified_backtest_engine import UnifiedBacktestEngine
            local.engine = UnifiedBacktestEngine()
        return local.engine

    def _run_real_backtest_analysis_safe(self, stock, strategy):
        """线程安全的回测分析执行（带异常处理）"""
        try:
            return self._run_real_backtest_analysis(stock, strategy)
        except Exception as e:
            logger.error(f"回测分析执行失败: {stock['code']} - {strategy}: {str(e)}")
            # 返回带 error 的结果而非 None,让上层计失败并在表里明示
            return {'stock_code': stock.get('code','unknown'),
                    'stock_name': stock.get('name','unknown'),
                    'strategy': strategy, 'return_rate': None,
                    'sharpe_ratio': None, 'max_drawdown': None,
                    'win_rate': None, 'total_trades': 0,
                    'analysis_time': time.strftime("%Y-%m-%d %H:%M:%S"),
                    'error': str(e)}

    def _should_update_ui(self):
        """判断是否应该更新UI（节流控制）"""
        import time
        current_time = time.time() * 1000
        interval = getattr(self, '_ui_update_interval', 500)
        if current_time - getattr(self, '_last_ui_update_time', 0) >= interval:
            self._last_ui_update_time = current_time
            return True
        return False

    def _schedule_ui_update(self, result, completed, total, stock, strategy, generation=None):
        """调度UI更新（带节流）"""
        if self._should_update_ui():
            self._post_to_ui(lambda r=result: self._update_batch_task_result(r),
                             generation=generation)
            self._post_to_ui(lambda: self._add_batch_log(
                f"完成分析: {stock['code']} - {strategy}"), generation=generation)

    @staticmethod
    def _kline_quality_flags(data):
        """attrs 降级/陈旧/部分/错误标记严格判定;垃圾值按未评估降级。"""
        from core.bool_parsing import strict_bool as _sb, is_valid_bool_value as _ivb
        _a = getattr(data, 'attrs', {}) or {}
        _flags = {'degraded': False, 'stale': False, 'partial': False,
                  'error': None, 'reasons': []}
        for _k, _target in (('degraded', 'degraded'), ('is_degraded', 'degraded'),
                            ('stale', 'stale'), ('partial', 'partial')):
            if _k in _a and _a[_k] is not None:
                if not _ivb(_a[_k]):
                    _flags[_target] = True
                    _flags['reasons'].append(f'{_k}=unevaluated')
                elif _sb(_a[_k]):
                    _flags[_target] = True
                    _flags['reasons'].append(_k)
        _status = str(_a.get('status') or '').strip().lower()
        if _status in ('degraded', 'partial', 'stale', 'error', 'failed'):
            _flags['degraded'] = True
            _flags['reasons'].append(f'status={_status}')
        if 'complete' in _a and _a['complete'] is not None and \
                (not _ivb(_a['complete']) or not _sb(_a['complete'])):
            _flags['degraded'] = True
            _flags['partial'] = True
            _flags['reasons'].append('complete=unevaluated_or_false')
        if _a.get('error'):
            _flags['error'] = str(_a['error'])
            _flags['reasons'].append('error')
        if _flags['stale'] or _flags['partial']:
            _flags['degraded'] = True
        return _flags

    @staticmethod
    def _validate_kline_identity(data, stock_code):
        """返回帧身份(列大小写/别名+attrs)与请求互核;错票/多标的/空身份
        返回错误字符串,无身份信息或一致返回 None。"""
        import re as _re
        def _canon(c):
            if not isinstance(c, str):
                return c
            _k = _re.sub(r'[^0-9a-z\u4e00-\u9fff]', '', c.strip().lower())
            return {'symbol': 'symbol', 'code': 'code',
                    'stockcode': 'stock_code', 'tscode': 'ts_code',
                    'ticker': 'ticker', 'securitycode': 'stock_code'}.get(_k, c)
        from core.symbol_identity import identity_conflict as _ic
        _vals = [str(stock_code)]
        _cols = list(getattr(data, 'columns', [])) if hasattr(data, 'columns') else []
        for _c in _cols:
            if _canon(_c) in ('symbol', 'code', 'stock_code', 'ts_code', 'ticker'):
                _raw = list(data[_c])
                if any(v is None or str(v).strip() in ('', 'nan', 'None', 'NaN', '<NA>')
                       for v in _raw):
                    return f'K线身份列{_c}含空身份行,拒绝交付'
                _uniq = list(dict.fromkeys(str(v).strip() for v in _raw))
                if len(_uniq) != 1:
                    return f'K线身份列{_c}多标的面板,拒绝交付批量回测: {_uniq[:5]!r}'
                _vals.append(_uniq[0])
        _a = getattr(data, 'attrs', {}) or {}
        for _k in ('symbol', 'code', 'stock_code', 'ts_code', 'ticker'):
            if _a.get(_k) is not None and str(_a[_k]).strip() != '':
                _vals.append(str(_a[_k]).strip())
        if len(_vals) > 1 and _ic(_vals):
            return f'K线身份与请求不一致,错票拒绝交付: 请求{stock_code!r} 数据{_vals[1:]!r}'
        return None

    def _get_cached_kline_data(self, stock_code, period='D', count=250):
        """获取K线数据（带缓存）:身份互核错票拒绝;degraded/stale/partial
        不入缓存且 attrs 规范化标记,供回测结果传导降级披露;error 拒绝交付。"""
        if not hasattr(self, '_kline_cache'):
            self._kline_cache = {}

        cache_key = f"{stock_code}_{period}_{count}"
        timeout = getattr(self, '_kline_cache_timeout', 300)

        if cache_key in self._kline_cache:
            cached_data, cached_time = self._kline_cache[cache_key]
            if is_fresh_ts(cached_time, timeout):
                _id_err = self._validate_kline_identity(cached_data, stock_code)
                _flags = self._kline_quality_flags(cached_data)
                if _id_err or _flags['error']:
                    logger.error(f"缓存K线拒绝交付: {stock_code}: {_id_err or _flags['error']}")
                    self._kline_cache.pop(cache_key, None)
                    self._last_kline_error = _id_err or _flags['error']
                    return None
                if _flags['degraded']:
                    # 缓存已被污染为降级:淘汰并重新取数,不原样当正常交付
                    self._kline_cache.pop(cache_key, None)
                else:
                    logger.debug(f"使用缓存K线数据: {stock_code}")
                    return cached_data.copy() if hasattr(cached_data, 'copy') else cached_data

        try:
            from core.containers import get_service_container
            service_container = get_service_container()
            if service_container:
                from core.services.stock_service import StockService
                stock_service = service_container.resolve(StockService)
                if stock_service and hasattr(stock_service, 'get_kline_data'):
                    data = stock_service.get_kline_data(stock_code, period, count)
                    import time
                    if data is None or (hasattr(data, 'empty') and data.empty):
                        return data
                    _id_err = self._validate_kline_identity(data, stock_code)
                    _flags = self._kline_quality_flags(data)
                    if _id_err or _flags['error']:
                        logger.error(f"K线拒绝交付: {stock_code}: {_id_err or _flags['error']}")
                        self._last_kline_error = _id_err or _flags['error']
                        return None
                    if _flags['degraded']:
                        # 降级数据可交付但必须显式标记,结果层传导披露;不入缓存
                        try:
                            data = data.copy()
                            data.attrs = dict(getattr(data, 'attrs', {}) or {})
                            data.attrs['degraded'] = True
                            data.attrs['stale'] = bool(_flags['stale'])
                            data.attrs['partial'] = bool(_flags['partial'])
                            data.attrs['data_quality_reasons'] = list(_flags['reasons'])
                        except Exception:
                            pass
                        return data
                    self._kline_cache[cache_key] = (data.copy() if hasattr(data, 'copy') else data, time.time())
                    while len(self._kline_cache) > 128: self._kline_cache.pop(next(iter(self._kline_cache)))
                    return data
        except Exception as e:
            logger.warning(f"获取K线数据失败: {stock_code}: {str(e)}")

        return None

    def _run_real_backtest_analysis(self, stock, strategy):
        """运行真实的回测分析"""
        try:
            if hasattr(self, 'trading_widget') and self.trading_widget:
                try:
                    from core.containers import get_service_container
                    service_container = get_service_container()

                    if service_container:
                        from core.services.stock_service import StockService
                        stock_service = service_container.resolve(StockService)

                        if stock_service and hasattr(stock_service, 'get_kline_data'):
                            start_date = self.enhanced_batch_analysis_config.get('start_date')
                            end_date = self.enhanced_batch_analysis_config.get('end_date')
                            if not start_date or not end_date:
                                raise ValueError('批量回测未配置起止日期,拒绝用硬编码区间冒充所选区间')
                            initial_capital = self.enhanced_batch_analysis_config.get('initial_capital', 100000)
                            commission = self.enhanced_batch_analysis_config.get('commission', 0.003)
                            slippage = self.enhanced_batch_analysis_config.get('slippage', 0.001)

                            try:
                                from datetime import date as _date
                                _sd = _date.fromisoformat(str(start_date)[:10])
                                _ed = _date.fromisoformat(str(end_date)[:10])
                                if _ed < _sd:
                                    raise ValueError(f'结束日期 {_ed} 早于开始日期 {_sd}')
                                # 按区间长度取足K线(交易日约占自然日0.7,留预热缓冲),再真裁剪
                                _need = int((_date.today() - _sd).days * 0.75) + 120
                                kline_data = self._get_cached_kline_data(
                                    stock['code'],
                                    period='D',
                                    count=max(250, min(_need, 8000))
                                )
                                _coverage = None
                                _dq = self._kline_quality_flags(kline_data) \
                                    if kline_data is not None else \
                                    {'degraded': False, 'stale': False,
                                     'partial': False, 'error': None, 'reasons': []}
                                if kline_data is not None and len(kline_data) > 0:
                                    kline_data, _coverage = self._crop_kline_to_range(kline_data, _sd, _ed)
                                    if kline_data is None or len(kline_data) == 0:
                                        raise ValueError(f'所选区间 {_sd}~{_ed} 内无K线数据,拒绝用区间外数据冒充')

                                if kline_data is not None and len(kline_data) > 0:
                                    # 创建模式上下文 (使用面板配置的真实起止日期, H2)
                                    mode_context = ModeContext.create_backtest(
                                        start_date=start_date,
                                        end_date=end_date
                                    )
                                    
                                    backtest_engine = self._get_backtest_engine()
                                    
                                    # 引擎统一接收 mode_context 属性 (鸭子类型,
                                    # 不以 isinstance 排除替身/子类引擎)
                                    backtest_engine.mode_context = mode_context

                                    signal_col = 'signal'
                                    if signal_col not in kline_data.columns:
                                        kline_data = self._generate_technical_signals(kline_data, strategy)

                                    if signal_col in kline_data.columns:
                                        result = backtest_engine.run_backtest(
                                            data=kline_data,
                                            signal_col=signal_col,
                                            price_col='close',
                                            initial_capital=initial_capital,
                                            commission_pct=commission,
                                            slippage_pct=slippage,
                                            mode_context=mode_context  # 传递 mode_context
                                        )

                                        # 处理 DataFrame 返回值
                                        if isinstance(result, pd.DataFrame):
                                            # 从 DataFrame 中提取指标
                                            final_capital = result['capital'].iloc[-1] if 'capital' in result.columns else initial_capital
                                            total_return = ((final_capital - initial_capital) / initial_capital) if initial_capital > 0 else 0  # fraction; _format_pct multiplies
                                            max_dd = (result['capital'].cummax() - result['capital']).max() if 'capital' in result.columns else 0
                                            
                                            # 计算交易次数
                                            signal_changes = result['signal'].diff().abs() if 'signal' in result.columns else 0
                                            total_trades = int(signal_changes.sum()) if hasattr(signal_changes, 'sum') else 0
                                            
                                            analysis_result = {
                                                'stock_code': stock['code'],
                                                'stock_name': stock['name'],
                                                'strategy': strategy,
                                                'return_rate': total_return,
                                                'sharpe_ratio': None,
                                                'max_drawdown': max_dd / initial_capital if initial_capital > 0 else 0,
                                                'win_rate': None,
                                                'total_trades': total_trades,
                                                'final_capital': final_capital,
                                                'initial_capital': initial_capital,
                                                'analysis_time': time.strftime("%Y-%m-%d %H:%M:%S"),
                                                'coverage': _coverage,
                                                'degraded': bool((_coverage and _coverage.get('partial')) or _dq['degraded']),
                                                'stale': bool(_dq['stale']),
                                                'partial': bool(_dq['partial'] or (_coverage and _coverage.get('partial'))),
                                                'data_quality_reasons': list(_dq['reasons']),
                                                'signal_basis': 'generic_name_rule_not_strategy_config',
                                            }
                                            self._publish_batch_analysis_event(analysis_result)
                                            return analysis_result
                                        elif result and 'metrics' in result:
                                            metrics = result['metrics']
                                            analysis_result = {
                                                'stock_code': stock['code'],
                                                'stock_name': stock['name'],
                                                'strategy': strategy,
                                                'return_rate': metrics.get('total_return'),
                                                'sharpe_ratio': metrics.get('sharpe_ratio'),
                                                'max_drawdown': (abs(metrics['max_drawdown']) if metrics.get('max_drawdown') is not None else None),
                                                'win_rate': metrics.get('win_rate'),
                                                'total_trades': metrics.get('total_trades'),
                                                'analysis_time': time.strftime("%Y-%m-%d %H:%M:%S"),
                                                'coverage': _coverage,
                                                'degraded': bool((_coverage and _coverage.get('partial')) or _dq['degraded']),
                                                'stale': bool(_dq['stale']),
                                                'partial': bool(_dq['partial'] or (_coverage and _coverage.get('partial'))),
                                                'data_quality_reasons': list(_dq['reasons']),
                                                'signal_basis': 'generic_name_rule_not_strategy_config',
                                            }
                                            self._publish_batch_analysis_event(analysis_result)
                                            return analysis_result
                                else:
                                    self._post_to_ui(lambda sc=stock: self._add_batch_log(f"无法获取数据: {sc['code']}，返回空结果"))
                            except Exception as data_error:
                                self._post_to_ui(lambda _m=f"获取数据失败: {stock['code']} - {str(data_error)}，返回空结果": self._add_batch_log(_m))
                        else:
                            self._post_to_ui(lambda _m=f"股票服务不可用，返回空结果: {stock['code']}": self._add_batch_log(_m))
                    else:
                        self._post_to_ui(lambda _m=f"服务容器不可用，返回空结果: {stock['code']}": self._add_batch_log(_m))
                except Exception as e:
                    self._post_to_ui(lambda _m=f"调用真实回测失败: {str(e)}，返回空结果": self._add_batch_log(_m))

            mock_result = self._generate_improved_mock_result(stock, strategy)
            # 数据不可用不发布 AnalysisCompleteEvent,不冒充分析完成
            return mock_result
        except Exception as e:
            return {
                'stock_code': stock['code'],
                'stock_name': stock['name'],
                'strategy': strategy,
                'return_rate': None,
                'sharpe_ratio': None,
                'max_drawdown': None,
                'win_rate': None,
                'total_trades': None,
                'analysis_time': time.strftime("%Y-%m-%d %H:%M:%S"),
                'error': str(e)
            }

    def _publish_batch_analysis_event(self, result):
        """发布批量分析完成事件到事件总线"""
        try:
            from core.events import get_event_bus
            event_bus = get_event_bus()
            if event_bus:
                from core.events.types import AnalysisCompleteEvent
                event = AnalysisCompleteEvent(
                    stock_code=result.get('stock_code'),
                    analysis_type=result.get('strategy', 'batch_analysis'),
                    results=result
                )
                event_bus.publish(event)
                logger.debug(f"发布批量分析事件: {result.get('stock_code')} - {result.get('strategy')}")
        except Exception as e:
            logger.warning(f"发布事件失败: {str(e)}")

    def _crop_kline_to_range(self, data, start_date, end_date):
        """按所选起止日期真裁剪K线,返回(裁剪后数据,覆盖披露);无日期列 fail-closed。"""
        import pandas as pd
        df = data.copy()
        date_col = next((c for c in ('date', 'datetime', 'time', 'trade_date', '日期') if c in df.columns), None)
        if date_col is not None:
            dates = pd.to_datetime(df[date_col], errors='coerce')
        elif isinstance(df.index, pd.DatetimeIndex):
            dates = pd.Series(df.index, index=df.index)
        else:
            raise ValueError('K线无日期列/时间索引,无法按所选区间裁剪,拒绝用最新数据冒充历史区间')
        if dates.isna().all():
            raise ValueError('K线日期全部不可解析,拒绝回测')
        mask = (dates.dt.date >= start_date) & (dates.dt.date <= end_date)
        cropped = df[mask].copy()
        if len(cropped) == 0:
            return cropped, {'requested_start': str(start_date), 'requested_end': str(end_date),
                             'actual_start': None, 'actual_end': None, 'bars': 0, 'partial': True}
        actual_start = dates[mask].min().date()
        actual_end = dates[mask].max().date()
        # 起点晚于所选开始>10自然日或终点早于所选结束>10自然日视为覆盖不足
        partial = (actual_start - start_date).days > 10 or (end_date - actual_end).days > 10
        return cropped, {'requested_start': str(start_date), 'requested_end': str(end_date),
                         'actual_start': str(actual_start), 'actual_end': str(actual_end),
                         'bars': int(len(cropped)), 'partial': bool(partial)}

    def _generate_technical_signals(self, data, strategy):
        """按策略名称的通用技术规则生成信号,指标由OHLCV真算;未知策略 fail-closed,
        不以动量信号冒充所选策略。结果须以 signal_basis 披露非策略配置执行。"""
        import numpy as np
        import pandas as pd
        data = data.copy()
        if not isinstance(strategy, str):
            meta = getattr(strategy, 'metadata', {}) or {}
            strategy = str(meta.get('name') or getattr(strategy, 'plugin_type', '')
                           or getattr(strategy, 'strategy_id', '') or strategy)
        if 'close' not in data.columns:
            raise ValueError('K线缺close列,无法生成信号')
        close = pd.to_numeric(data['close'], errors='coerce')
        if close.notna().sum() < 30:
            raise ValueError(f'有效收盘价仅{int(close.notna().sum())}根,不足以计算指标信号')
        signal = pd.Series(0, index=data.index, dtype=float)

        if "MACD" not in strategy and ("MA" in strategy or "均线" in strategy):
            ma5 = close.rolling(5).mean()
            ma20 = close.rolling(20).mean()
            signal[ma5 > ma20] = 1
            signal[ma5 < ma20] = -1
            signal[ma20.isna()] = 0
        elif "MACD" in strategy:
            ema12 = close.ewm(span=12, adjust=False).mean()
            ema26 = close.ewm(span=26, adjust=False).mean()
            macd = ema12 - ema26
            macd_signal = macd.ewm(span=9, adjust=False).mean()
            signal[macd > macd_signal] = 1
            signal[macd < macd_signal] = -1
            signal.iloc[:35] = 0  # 预热期不产信号
        elif "RSI" in strategy:
            delta = close.diff()
            gain = delta.clip(lower=0).ewm(alpha=1/14, adjust=False).mean()
            loss = (-delta.clip(upper=0)).ewm(alpha=1/14, adjust=False).mean()
            rsi = 100 - 100 / (1 + gain / loss.replace(0, np.nan))
            signal[rsi < 30] = 1
            signal[rsi > 70] = -1
            signal[rsi.isna()] = 0
        elif "KDJ" in strategy:
            if not {'high', 'low'}.issubset(data.columns):
                raise ValueError('KDJ信号需high/low列,数据缺失拒绝全零信号冒充')
            low9 = pd.to_numeric(data['low'], errors='coerce').rolling(9).min()
            high9 = pd.to_numeric(data['high'], errors='coerce').rolling(9).max()
            rsv = (close - low9) / (high9 - low9).replace(0, np.nan) * 100
            k = rsv.ewm(alpha=1/3, adjust=False).mean()
            d = k.ewm(alpha=1/3, adjust=False).mean()
            signal[k > d] = 1
            signal[k < d] = -1
            signal[k.isna() | d.isna()] = 0
        elif "布林" in strategy or "BOLL" in strategy.upper():
            mid = close.rolling(20).mean()
            std = close.rolling(20).std()
            signal[close < mid - 2 * std] = 1
            signal[close > mid + 2 * std] = -1
            signal[mid.isna()] = 0
        else:
            raise ValueError(f'策略 {strategy!r} 无可执行的通用技术规则,拒绝以动量信号冒充该策略回测')
        data['signal'] = signal.fillna(0)
        return data

    def _generate_improved_mock_result(self, stock, strategy):
        """返回空结果而非模拟数据，确保用户不会基于虚假数据做决策"""
        logger.warning(
            f"批量分析: 无法获取 {stock.get('code', 'unknown')} 的真实数据，"
            f"策略={strategy}，返回空结果。请检查数据源配置和网络连接。"
        )
        return {
            'stock_code': stock.get('code', 'unknown'),
            'stock_name': stock.get('name', 'unknown'),
            'strategy': strategy,
            'return_rate': None,
            'sharpe_ratio': None,
            'max_drawdown': None,
            'win_rate': None,
            'total_trades': 0,
            'analysis_time': time.strftime("%Y-%m-%d %H:%M:%S"),
            'error': '数据不可用，无法执行真实回测分析',
            'data_unavailable': True
        }

    def stop_enhanced_batch_analysis(self):
        """请求停止:已执行任务无法强制中断,generation 作废后其结果
        丢弃;文案只报已请求,不冒充线程已停。"""
        if not getattr(self, '_batch_analysis_running', False):
            self._reset_batch_ui_state()
            self._add_batch_log("批量分析未在运行")
            return False
        self._batch_generation = getattr(self, '_batch_generation', 0) + 1
        self._batch_analysis_running = False
        self._reset_batch_ui_state()
        self._add_batch_log("批量分析停止已请求,正在执行的任务结果将丢弃")
        return True

    def _reset_batch_ui_state(self):
        """重置批量分析UI状态"""
        self.batch_start_btn.setEnabled(True)
        self.batch_stop_btn.setEnabled(False)

    def _update_batch_progress(self, progress):
        """更新批量分析进度"""
        self.batch_overall_progress.setValue(progress)

        total_tasks = int(self.batch_total_tasks_label.text())
        completed_tasks = int(total_tasks * progress / 100)
        remaining_tasks = total_tasks - completed_tasks

        self.batch_completed_tasks_label.setText(str(completed_tasks))
        self.batch_remaining_tasks_label.setText(str(remaining_tasks))

    def _update_batch_task_result(self, result):
        """更新批量分析任务结果"""
        row = self.batch_tasks_table.rowCount()
        self.batch_tasks_table.insertRow(row)

        self.batch_tasks_table.setItem(row, 0, QTableWidgetItem(result['stock_code']))
        self.batch_tasks_table.setItem(row, 1, QTableWidgetItem(result['stock_name']))
        self.batch_tasks_table.setItem(row, 2, QTableWidgetItem(str(result['strategy'])))
        _failed = bool(result.get('error') or result.get('data_unavailable'))
        self.batch_tasks_table.setItem(row, 3, QTableWidgetItem("失败" if _failed else "完成"))
        self.batch_tasks_table.setItem(row, 4, QTableWidgetItem("—" if _failed else "100%"))
        self.batch_tasks_table.setItem(row, 5, QTableWidgetItem(result['analysis_time']))

        self._add_batch_result_to_table(result)

    @staticmethod
    def _format_pct(value, digits=2):
        """格式化百分比值, 数据不可用时 (None) 显示为 N/A"""
        if value is None:
            return 'N/A'
        return f"{value:.{digits}%}"

    def _add_batch_result_to_table(self, result):
        """添加批量分析结果到表格"""
        row = self.batch_results_table.rowCount()
        self.batch_results_table.insertRow(row)

        self.batch_results_table.setItem(row, 0, QTableWidgetItem(result['stock_code']))
        self.batch_results_table.setItem(row, 1, QTableWidgetItem(result['stock_name']))
        self.batch_results_table.setItem(row, 2, QTableWidgetItem(str(result['strategy'])))
        self.batch_results_table.setItem(row, 3, QTableWidgetItem(self._format_pct(result['return_rate'])))
        self.batch_results_table.setItem(row, 4, QTableWidgetItem(
            'N/A' if result['sharpe_ratio'] is None else str(result['sharpe_ratio'])))
        self.batch_results_table.setItem(row, 5, QTableWidgetItem(self._format_pct(result['max_drawdown'])))
        self.batch_results_table.setItem(row, 6, QTableWidgetItem(self._format_pct(result['win_rate'], 1)))
        self.batch_results_table.setItem(row, 7, QTableWidgetItem(str(result['total_trades'])))

    def _on_enhanced_batch_analysis_finished(self, generation=None):
        """增强版批量分析完成处理(旧批次完成通知丢弃)"""
        if generation is not None and generation != getattr(self, '_batch_generation', None):
            return
        self._batch_analysis_running = False
        self._reset_batch_ui_state()
        self._update_batch_results_statistics()
        self.batch_tabs.setCurrentIndex(2)

        failed = getattr(self, '_batch_failed_count', 0)
        cancelled = getattr(self, '_batch_cancelled_count', 0)
        # 成功数只数无 error 的真实结果,不把失败/数据不可用冒充成功
        total_results = sum(1 for r in self.enhanced_batch_results
                            if not (r.get('error') or r.get('data_unavailable')))
        self._add_batch_log(f"批量分析结束，成功 {total_results} 个，失败 {failed} 个，取消 {cancelled} 个")

        QMessageBox.information(
            self, "分析结束", f"批量分析已结束！\n成功 {total_results} 个任务，失败 {failed} 个，取消 {cancelled} 个")

    def _update_batch_results_statistics(self):
        """更新批量分析结果统计"""
        if not self.enhanced_batch_results:
            for _a in ('batch_total_combinations_label','batch_profitable_combinations_label','batch_best_return_label','batch_worst_return_label','batch_avg_return_label','batch_best_sharpe_label'):
                _w=getattr(self,_a,None)
                if _w is not None: _w.setText('--')
            return

        total_combinations = len(self.enhanced_batch_results)
        self.batch_total_combinations_label.setText(str(total_combinations))

        # 过滤数据不可用结果, 数值统计仅基于真实可用数据 (H1)
        valid = [r for r in self.enhanced_batch_results if not (r.get('data_unavailable') or r.get('error'))]

        if not valid:
            # 全部结果数据不可用, 显示"暂无数据"并跳过数值计算
            self.batch_profitable_combinations_label.setText("--")
            self.batch_best_return_label.setText("暂无数据")
            self.batch_worst_return_label.setText("暂无数据")
            self.batch_avg_return_label.setText("暂无数据")
            self.batch_best_sharpe_label.setText("N/A")
            return

        import math as _m
        def _fin(v): return isinstance(v,(int,float)) and not isinstance(v,bool) and _m.isfinite(v)
        returns = [r['return_rate'] for r in valid if _fin(r.get('return_rate'))]
        sharpe_ratios = [r['sharpe_ratio'] for r in valid if _fin(r.get('sharpe_ratio'))]
        if not returns:
            self.batch_profitable_combinations_label.setText('--')
            for _a in ('batch_best_return_label','batch_worst_return_label','batch_avg_return_label','batch_best_sharpe_label'):
                getattr(self,_a).setText('N/A')
            return
        profitable_combinations = len([v for v in returns if v > 0])
        best_return = max(returns); worst_return = min(returns)
        avg_return = sum(returns) / len(returns)
        best_sharpe = max(sharpe_ratios) if sharpe_ratios else None

        self.batch_profitable_combinations_label.setText(str(profitable_combinations))
        self.batch_best_return_label.setText(f"{best_return:.2%}")
        self.batch_worst_return_label.setText(f"{worst_return:.2%}")
        self.batch_avg_return_label.setText(f"{avg_return:.2%}")
        self.batch_best_sharpe_label.setText(f"{best_sharpe:.2f}" if best_sharpe is not None else "N/A")

    def _sort_batch_results(self, sort_key):
        """排序批量分析结果"""
        if not self.enhanced_batch_results:
            return

        reverse = True
        # 数据不可用结果 (None 指标) 排序时按最小值处理, 避免 TypeError (H1)
        self.enhanced_batch_results.sort(
            key=lambda x: x.get(sort_key) if x.get(sort_key) is not None else float('-inf'),
            reverse=reverse)

        self.batch_results_table.setRowCount(0)
        for result in self.enhanced_batch_results:
            self._add_batch_result_to_table(result)

    def _filter_profitable_batch_results(self):
        """筛选盈利的批量分析组合"""
        if not self.enhanced_batch_results:
            return

        # 跳过数据不可用结果, 避免 None 比较报错 (H1)
        profitable_results = [
            r for r in self.enhanced_batch_results
            if not r.get('data_unavailable') and r['return_rate'] > 0]

        self.batch_results_table.setRowCount(0)
        for result in profitable_results:
            self._add_batch_result_to_table(result)

    def export_batch_results(self):
        """导出批量分析结果"""
        if not self.enhanced_batch_results:
            QMessageBox.warning(self, "警告", "没有可导出的结果")
            return

        file_path, _ = QFileDialog.getSaveFileName(
            self, "导出分析结果", "enhanced_batch_analysis_results.csv",
            "CSV文件 (*.csv);;Excel文件 (*.xlsx)"
        )

        if file_path:
            try:
                import pandas as pd
                df = pd.DataFrame(self.enhanced_batch_results)

                if file_path.endswith('.xlsx'):
                    df.to_excel(file_path, index=False)
                else:
                    df.to_csv(file_path, index=False, encoding='utf-8-sig')

                QMessageBox.information(self, "成功", f"结果已导出到: {file_path}")
                self._add_batch_log(f"结果已导出到: {file_path}")
            except Exception as e:
                show_user_error(self, "错误", e, context='导出失败:', level='critical')

    def _add_batch_log(self, message):
        """添加批量分析日志"""
        timestamp = time.strftime("%H:%M:%S")
        log_message = f"[{timestamp}] {message}"
        self.batch_log_text.append(log_message)

        scrollbar = self.batch_log_text.verticalScrollBar()
        scrollbar.setValue(scrollbar.maximum())

    def _clear_batch_log(self):
        """清空批量分析日志"""
        self.batch_log_text.clear()

    def _save_batch_log(self):
        """保存批量分析日志"""
        file_path, _ = QFileDialog.getSaveFileName(
            self, "保存日志", "enhanced_batch_analysis_log.txt", "文本文件 (*.txt)"
        )

        if file_path:
            try:
                with open(file_path, 'w', encoding='utf-8') as f:
                    f.write(self.batch_log_text.toPlainText())
                QMessageBox.information(self, "成功", f"日志已保存到: {file_path}")
            except Exception as e:
                show_user_error(self, "错误", e, context='保存日志失败:', level='critical')
