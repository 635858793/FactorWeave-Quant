from loguru import logger
"""
交互功能Mixin - 处理用户交互、拖拽、右键菜单、高亮等功能
"""
import traceback
from typing import Tuple
import numpy as np
import matplotlib.patches as mpatches
from PyQt5.QtWidgets import QAction, QActionGroup, QMenu, QFileDialog, QMessageBox, QApplication
from PyQt5.QtCore import QTimer
from PyQt5.QtGui import QPixmap
import io


def _valid_index(v, length=None):
    """合法索引:非bool整数(或整数值浮点),在[0,length)内;否则None。"""
    import math as _m
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, np.integer)):
        _i = int(v)
    elif isinstance(v, (float, np.floating)) and _m.isfinite(float(v)) and float(v).is_integer():
        _i = int(v)
    else:
        return None
    if _i < 0 or (length is not None and _i >= length):
        return None
    return _i


def _valid_confidence(v):
    """置信度须有限非bool且∈[0,1];2.0不钳制冒充,None不崩。"""
    import math as _m
    if isinstance(v, bool) or not isinstance(v, (int, float, np.integer, np.floating)):
        return None
    _f = float(v)
    return _f if _m.isfinite(_f) and 0.0 <= _f <= 1.0 else None


def _valid_price(v):
    import math as _m
    if isinstance(v, bool) or not isinstance(v, (int, float, np.integer, np.floating)):
        return None
    _f = float(v)
    return _f if _m.isfinite(_f) and _f > 0 else None


class InteractionMixin:
    """交互功能Mixin"""

    def dragEnterEvent(self, event):
        """处理拖拽进入事件"""
        if event.mimeData().hasText() or event.mimeData().hasFormat("text/plain"):
            event.acceptProposedAction()

    def dropEvent(self, event):
        """处理拖拽释放事件"""
        try:
            code, raw_text = self.parse_dragged_stock_code(event)
            if not code:
                self.show_no_data("拖拽内容无效")
                return
            data_manager = getattr(self, 'data_manager', None)
            if not data_manager:
                parent = self.parent()
                p = parent
                while p is not None:
                    if hasattr(p, 'data_manager') and p.data_manager:
                        data_manager = p.data_manager
                        break
                    p = p.parent()

            #  优先使用TET模式（AssetService）
            kdata = None
            try:
                from core.containers import get_service_container
                from core.services import AssetService
                from core.plugin_types import AssetType

                service_container = get_service_container()
                asset_service = service_container.resolve(AssetService)

                if asset_service:
                    kdata = asset_service.get_historical_data(
                        symbol=code,
                        asset_type=AssetType.STOCK_A,
                        period='D'
                    )
                    if kdata is not None and not kdata.empty:
                        self.update_chart({'kdata': kdata, 'stock_code': code})
                        return
            except Exception as e:
                logger.warning(f"TET模式拖拽数据获取失败: {e}")

            #  降级到传统data_manager
            if data_manager:
                kdata = data_manager.get_kdata(code)
                if kdata is not None and not kdata.empty:
                    self.update_chart({'kdata': kdata, 'stock_code': code})
                else:
                    self.show_no_data(f"无法获取 {code} 的数据")
            else:
                self.show_no_data("所有数据获取方式都失败")
        except Exception as e:
            logger.error(f"处理拖拽事件失败: {str(e)}")
            self.show_no_data("拖拽处理失败")

    def handle_external_drop_event(self, event):
        """处理外部拖拽事件"""
        self.dropEvent(event)

    def dragMoveEvent(self, event):
        """处理拖拽移动事件"""
        if event.mimeData().hasText() or event.mimeData().hasFormat("text/plain"):
            event.acceptProposedAction()

    @staticmethod
    def parse_dragged_stock_code(event):
        """解析拖拽事件中的股票代码"""
        raw_text = ""
        if event.mimeData().hasText():
            raw_text = event.mimeData().text().strip()
        elif event.mimeData().hasFormat("text/plain"):
            raw_text = str(event.mimeData().data(
                "text/plain"), encoding="utf-8").strip()
        if raw_text.startswith(""):
            raw_text = raw_text[1:].strip()
        code = raw_text.split()[0] if raw_text else ""
        return code, raw_text

    def resizeEvent(self, event):
        """处理窗口大小变化事件"""
        super().resizeEvent(event)
        # 只在尺寸变化幅度较大时重绘
        if event.oldSize().width() > 0 and event.oldSize().height() > 0:
            if abs(event.oldSize().width() - event.size().width()) < 10 and abs(event.oldSize().height() - event.size().height()) < 10:
                return  # 跳过微小变化
        QTimer.singleShot(0, self.canvas.draw_idle)
        self._optimize_display()

    def contextMenuEvent(self, event):
        """处理右键菜单事件"""
        menu = QMenu(self)
        # R279 修复：图表类型右键切换真实生效（此前 ContextMenuManager 的
        # chart_type_changed 信号全项目零消费，右键菜单为死 UI）。
        type_menu = menu.addMenu("图表类型")
        type_group = QActionGroup(type_menu)
        current_type = getattr(self, 'chart_type', None) or getattr(self, '_current_chart_type', None) or 'K线图'
        for name in ["K线图", "分时图", "美国线", "收盘价"]:
            act = QAction(name, type_menu)
            act.setCheckable(True)
            act.setChecked(name == current_type)
            act.triggered.connect(
                lambda checked, n=name: self._switch_chart_type(n))
            type_group.addAction(act)
            type_menu.addAction(act)

        save_action = menu.addAction("保存图表为图片")
        export_action = menu.addAction("导出K线/指标数据")
        indicator_action = menu.addAction("添加/隐藏指标")
        stat_action = menu.addAction("区间统计")
        highlight_action = menu.addAction("标记/高亮K线")
        replay_action = menu.addAction("历史回看/回放")
        copy_action = menu.addAction("复制图表到剪贴板")
        refresh_action = menu.addAction("刷新图表")
        clear_highlight_action = menu.addAction("清空高亮")
        action = menu.exec_(event.globalPos())
        if action == save_action:
            self.save_chart_image()
        elif action == export_action:
            self.export_kline_and_indicators()
        elif action == indicator_action:
            # R283: 原 request_indicator_dialog 信号全项目零消费者（死入口）。
            # 回收复用"指标▼"菜单（QMenu 指标列表 → region_indicator_selected → 下拉框链路）。
            self._show_region_indicator_menu(event.globalPos())
        elif action == stat_action:
            self.trigger_stat_dialog()
        elif action == highlight_action:
            self.mark_highlight_candle(event)
        elif action == replay_action:
            self.toggle_replay()
        elif action == copy_action:
            self.copy_chart_to_clipboard()
        elif action == refresh_action:
            try:
                # 使用update_chart方法而不是refresh方法（R267: 使用完整数据源）
                if hasattr(self, 'current_kdata') and self.current_kdata is not None:
                    self.update_chart({'kdata': self._get_render_kdata() if hasattr(self, '_get_render_kdata') else self.current_kdata})
                else:
                    self.show_no_data("无数据")
            except Exception as e:
                if True:  # 使用Loguru日志
                    logger.error(f"刷新图表失败: {str(e)}")
                if hasattr(self, 'error_occurred'):
                    self.error_occurred.emit(f"刷新图表失败: {str(e)}")
        elif action == clear_highlight_action:
            self.clear_highlighted_candles()

    def _switch_chart_type(self, chart_type: str):
        """R279：右键菜单图表类型切换——就地重渲染当前K线（无需重新取数）

        与中间面板工具栏"图表类型"下拉走同一渲染入口（update_chart 带 chart_type）。
        """
        try:
            self.chart_type = chart_type
            self._current_chart_type = chart_type
            kdata = None
            if hasattr(self, '_get_render_kdata'):
                try:
                    kdata = self._get_render_kdata()
                except Exception:
                    kdata = None
            if kdata is None:
                kdata = getattr(self, 'current_kdata', None)
            if kdata is None or (hasattr(kdata, 'empty') and kdata.empty):
                logger.warning("切换图表类型失败：当前无K线数据")
                return
            self.update_chart({
                'kdata': kdata,
                'chart_type': chart_type,
                'title': getattr(self, 'stock_name', None),
            })
            logger.info(f"图表类型已切换为: {chart_type}")
        except Exception as e:
            logger.error(f"切换图表类型失败: {e}")

    def save_chart_image(self):
        """保存图表为图片"""
        try:
            file_path, _ = QFileDialog.getSaveFileName(
                self, "保存图表", "", "PNG Files (*.png);;JPEG Files (*.jpg);;PDF Files (*.pdf)")
            if file_path:
                self.figure.savefig(file_path)
                logger.info(f"图表已保存到: {file_path}")
        except Exception as e:
            logger.error(f"保存图表失败: {str(e)}")

    def export_kline_and_indicators(self):
        """导出K线和指标数据"""
        try:
            if self.current_kdata is None or self.current_kdata.empty:
                QMessageBox.warning(self, "提示", "当前无K线数据可导出！")
                return
            df = self.current_kdata.copy()
            # 合并所有已绘制指标（假设指标已添加为df列）
            # 可扩展：遍历self.active_indicators，合并指标数据
            file_path, _ = QFileDialog.getSaveFileName(
                self, "导出K线/指标数据", "", "CSV Files (*.csv)")
            if file_path:
                df.to_csv(file_path, index=False, encoding='utf-8-sig')
                logger.info(f"K线/指标数据已导出到: {file_path}")
        except Exception as e:
            logger.error(f"导出K线/指标数据失败: {str(e)}")

    def trigger_stat_dialog(self):
        """触发统计对话框"""
        # 统计当前缩放区间或鼠标选区
        try:
            if self.current_kdata is None or self.current_kdata.empty:
                QMessageBox.warning(self, "提示", "当前无K线数据可统计！")
                return
            # 取当前X轴可见范围
            xlim = self.price_ax.get_xlim()
            start_idx = int(max(0, round(xlim[0])))
            end_idx = int(min(len(self.current_kdata)-1, round(xlim[1])))
            self.request_stat_dialog.emit((start_idx, end_idx))
        except Exception as e:
            logger.error(f"区间统计失败: {str(e)}")

    def mark_highlight_candle(self, event):
        """标记高亮K线"""
        # 标记鼠标所在K线为高亮
        try:
            if self.current_kdata is None or self.current_kdata.empty:
                return
            # 计算鼠标在axes中的xdata
            pos = self.price_ax.transData.inverted().transform((event.x(), event.y()))
            x_idx = int(round(pos[0]))
            if 0 <= x_idx < len(self.current_kdata):
                if not hasattr(self, 'highlighted_indices'):
                    self.highlighted_indices = set()
                self.highlighted_indices.add(x_idx)
                self.refresh()
        except Exception as e:
            logger.error(f"标记高亮K线失败: {str(e)}")

    def clear_highlighted_candles(self):
        """清空高亮K线"""
        if hasattr(self, 'highlighted_indices'):
            self.highlighted_indices.clear()
        self.refresh()

    def toggle_replay(self):
        """切换历史回放"""
        # 历史回看/回放动画
        try:
            if hasattr(self, '_replay_timer') and self._replay_timer and self._replay_timer.isActive():
                self._replay_timer.stop()
                self._replay_timer = None
                self._replay_index = None
                return
            if self.current_kdata is None or self.current_kdata.empty:
                return
            self._replay_index = 10  # 从第10根K线开始
            self._replay_timer = QTimer(self)
            self._replay_timer.timeout.connect(self._replay_step)
            self._replay_timer.start(100)
        except Exception as e:
            logger.error(f"历史回看/回放启动失败: {str(e)}")

    def _replay_step(self):
        """回放步骤"""
        if not hasattr(self, '_replay_index') or self._replay_index is None or self.current_kdata is None:
            return
        if self._replay_index >= len(self.current_kdata):
            if hasattr(self, '_replay_timer') and self._replay_timer:
                self._replay_timer.stop()
            self._replay_index = None
            return
        # 只显示前self._replay_index根K线
        self.update_chart(
            {'kdata': self.current_kdata.iloc[:self._replay_index]})
        self._replay_index += 1

    def copy_chart_to_clipboard(self):
        """复制图表到剪贴板"""
        try:
            buf = io.BytesIO()
            self.figure.savefig(buf, format='png')
            buf.seek(0)
            pixmap = QPixmap()
            pixmap.loadFromData(buf.read(), 'PNG')
            QApplication.clipboard().setPixmap(pixmap)
            logger.info("图表已复制到剪贴板")
        except Exception as e:
            logger.error(f"复制图表到剪贴板失败: {str(e)}")

    def on_indicator_selected(self, indicators: list):
        """接收指标选择结果，更新active_indicators并刷新图表"""
        self.active_indicators = indicators
        # 修复：传入当前K线数据，否则update_chart会因data=None直接返回（R267: 使用完整数据源）
        if hasattr(self, 'current_kdata') and self.current_kdata is not None and not self.current_kdata.empty:
            self.update_chart({'kdata': self._get_render_kdata() if hasattr(self, '_get_render_kdata') else self.current_kdata})
        else:
            logger.warning("on_indicator_selected: 没有可用的K线数据，无法更新图表")

    def _on_indicator_changed(self, indicators):
        """多屏同步所有激活指标，仅同步选中项（已废弃，自动同步主窗口get_current_indicators）"""
        # 修复：传入当前K线数据，否则update_chart会因data=None直接返回（R267: 使用完整数据源）
        if hasattr(self, 'current_kdata') and self.current_kdata is not None and not self.current_kdata.empty:
            self.update_chart({'kdata': self._get_render_kdata() if hasattr(self, '_get_render_kdata') else self.current_kdata})
        else:
            logger.warning("_on_indicator_changed: 没有可用的K线数据，无法更新图表")

    # 删除冲突的refresh方法，使用ChartWidget或utility_mixin中的实现

    def plot_patterns(self, pattern_signals: list, highlight_index: int = None):
        """
        专业化形态信号显示：使用彩色箭头标记，默认隐藏浮窗，集成到十字光标显示
        Args:
            pattern_signals: List[dict]，每个dict至少包含 'index', 'pattern', 'signal', 'confidence' 等字段
        """
        if not hasattr(self, 'price_ax') or self.current_kdata is None or not pattern_signals:
            return

        ax = self.price_ax
        kdata = self.current_kdata
        x = np.arange(len(kdata))

        # 专业化颜色配置 - 参考同花顺、东方财富等软件（中国股市习惯：买入=亮红色，卖出=亮绿色）
        signal_colors = {
            'buy': '#FF0000',      # 买入信号 - 亮红色箭头向上
            'sell': '#00FF00',     # 卖出信号 - 亮绿色箭头向下
            'neutral': '#FFB000'   # 中性信号 - 橙色圆点
        }

        # 置信度透明度映射
        def get_alpha(confidence):
            if confidence >= 0.8:
                return 1.0
            elif confidence >= 0.6:
                return 0.8
            else:
                return 0.6

        # 存储形态信息供十字光标使用
        self._pattern_info = {}

        # 统计有效和无效的形态信号
        valid_patterns = 0
        invalid_patterns = 0

        if not isinstance(pattern_signals, (list, tuple)):
            self._pattern_valid_count = 0
            self._pattern_invalid_count = 1
            return
        for pat in pattern_signals:
            if not isinstance(pat, dict):
                invalid_patterns += 1
                continue
            idx = _valid_index(pat.get('index'), len(kdata))
            if idx is None:
                invalid_patterns += 1
                continue
            if _valid_confidence(pat.get('confidence', 0)) is None:
                invalid_patterns += 1
                continue
            _row = kdata.iloc[idx]
            if any(_valid_price(_row.get(_c)) is None for _c in ('high', 'low', 'close')):
                invalid_patterns += 1
                continue
            valid_patterns += 1

            pattern_name = pat.get(
                'pattern_name', pat.get('pattern', 'Unknown'))
            signal = pat.get('signal', 'neutral')
            confidence = _valid_confidence(pat.get('confidence', 0))
            price = kdata.iloc[idx]['high'] if signal == 'buy' else kdata.iloc[idx]['low']

            # 获取颜色和透明度
            color = signal_colors.get(signal, signal_colors['neutral'])
            alpha = get_alpha(confidence)

            # 绘制专业箭头标记
            if signal == 'buy':
                # 买入信号：空心向上三角，位于K线下方
                arrow_y = kdata.iloc[idx]['low'] - \
                    (kdata.iloc[idx]['high'] - kdata.iloc[idx]['low']) * 0.15
                ax.scatter(idx, arrow_y, marker='^', s=80, facecolors='none',
                           edgecolors=color, linewidths=0.8, alpha=alpha, zorder=100)
            elif signal == 'sell':
                # 卖出信号：空心向下三角，位于K线上方
                arrow_y = kdata.iloc[idx]['high'] + \
                    (kdata.iloc[idx]['high'] - kdata.iloc[idx]['low']) * 0.15
                ax.scatter(idx, arrow_y, marker='v', s=80, facecolors='none',
                           edgecolors=color, linewidths=0.8, alpha=alpha, zorder=100)
            else:
                # 中性信号：空心圆点，位于收盘价位置
                ax.scatter(idx, kdata.iloc[idx]['close'], marker='o', s=60, facecolors='none',
                           edgecolors=color, linewidths=0.8, alpha=alpha, zorder=100)

            # 存储形态信息供十字光标显示
            self._pattern_info[idx] = {
                'pattern_name': pattern_name,
                'signal': signal,
                'confidence': confidence,
                'signal_cn': {'buy': '买入', 'sell': '卖出', 'neutral': '中性'}.get(signal, signal),
                'price': kdata.iloc[idx]['close'],
                'datetime': kdata.index[idx].strftime('%Y-%m-%d') if hasattr(kdata.index[idx], 'strftime') else str(kdata.index[idx])
            }

        self._pattern_valid_count = valid_patterns
        self._pattern_invalid_count = invalid_patterns
        # 记录绘制结果
        logger.info(
            f"形态信号绘制完成: 有效 {valid_patterns} 个, 无效 {invalid_patterns} 个")

        # 高亮特定形态（如果指定）
        highlight_index = _valid_index(highlight_index, len(kdata))
        if highlight_index is not None and highlight_index in self._pattern_info:
            # 添加高亮背景
            ax.axvspan(highlight_index-0.4, highlight_index+0.4,
                       color='yellow', alpha=0.2, zorder=50)

        self.canvas.draw_idle()
        # R279 修复：形态绘制后失效十字光标 blit 背景（同 signal_mixin），
        # 避免鼠标移入时 restore_region 恢复旧快照擦除形态标记
        if hasattr(self, '_invalidate_crosshair_background'):
            self._invalidate_crosshair_background()
        self._current_pattern_signals = pattern_signals
        self._highlight_index = highlight_index

    def highlight_pattern(self, idx: int):
        """外部调用高亮指定K线索引的形态"""
        if hasattr(self, '_current_pattern_signals'):
            self.plot_patterns(self._current_pattern_signals,
                               highlight_index=idx)

    def highlight_signals(self, signals):
        """高亮指定信号"""
        try:
            # 清除旧高亮
            self.clear_signal_highlight()

            if not signals or not hasattr(self, 'price_ax') or not self.price_ax:
                return

            # 绘制高亮效果:合法索引+有限正价格才高亮,坏信号跳过计invalid不落(0,0)
            _klen = len(self.current_kdata) if getattr(self, 'current_kdata', None) is not None else None
            _valid = []
            self._highlight_invalid_count = 0
            for signal in signals if isinstance(signals, (list, tuple)) else []:
                if not isinstance(signal, dict):
                    self._highlight_invalid_count += 1
                    continue
                _idx = _valid_index(signal.get('index'), _klen)
                _price = _valid_price(signal.get('price'))
                if _idx is None or _price is None:
                    self._highlight_invalid_count += 1
                    continue
                _valid.append((_idx, _price, signal))
            if not _valid:
                return
            highlight_artists = []
            for idx, price, signal in _valid:
                highlight_circle = self.price_ax.scatter(idx, price, s=200,
                                                         facecolors='none', edgecolors='yellow',
                                                         linewidths=3, alpha=0.8, zorder=30)
                highlight_artists.append(highlight_circle)
                highlight_text = self.price_ax.text(idx, price * 1.03, f"选中: {signal.get('type', '')}",
                                                    fontsize=10, ha='center', va='bottom',
                                                    color='yellow', fontweight='bold',
                                                    bbox=dict(boxstyle="round,pad=0.3", facecolor='black', alpha=0.7))
                highlight_artists.append(highlight_text)
            self._highlight_artists = highlight_artists
            if len(_valid) == 1:
                idx = _valid[0][0]
                current_xlim = self.price_ax.get_xlim()
                window_size = current_xlim[1] - current_xlim[0]
                self.price_ax.set_xlim(idx - window_size/2, idx + window_size/2)
            self.canvas.draw()
            # HV6：高亮（含 set_xlim 视图变化）后背景快照过时
            if hasattr(self, '_invalidate_crosshair_background'):
                self._invalidate_crosshair_background()

        except Exception as e:
            if True:  # 使用Loguru日志
                logger.error(f"高亮信号失败: {str(e)}")

    def clear_signal_highlight(self):
        """清除信号高亮"""
        try:
            # 移除高亮对象
            for artist in getattr(self, '_highlight_artists', []):
                try:
                    artist.remove()
                except Exception as e:
                    logger.debug(f"interaction_mixin: {e}")
            self._highlight_artists = []

            # 清除气泡提示
            for artist in getattr(self, '_tooltip_artists', []):
                try:
                    artist.remove()
                except Exception as e:
                    logger.debug(f"interaction_mixin: {e}")
            self._tooltip_artists = []

            self.canvas.draw()
            # HV6：清除高亮后背景快照过时
            if hasattr(self, '_invalidate_crosshair_background'):
                self._invalidate_crosshair_background()

        except Exception as e:
            if True:  # 使用Loguru日志
                logger.error(f"清除信号高亮失败: {str(e)}")
