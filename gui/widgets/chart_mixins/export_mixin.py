from loguru import logger
"""
导出功能Mixin - 处理图表导出、数据导出和剪贴板操作
"""
from typing import Optional, List, Dict, Any, Tuple
import io
import json
import pandas as pd
from PyQt5.QtWidgets import QFileDialog, QMessageBox, QApplication
from PyQt5.QtGui import QPixmap
from core.utils.user_error import show_user_error

class ExportMixin:
    """导出功能Mixin类 - 负责图表导出、数据导出和剪贴板操作"""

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

    def trigger_stat_dialog(self):
        """触发统计对话框 - 统计当前缩放区间或鼠标选区"""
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

    def export_chart_data(self, format_type: str = "csv") -> bool:
        """导出图表数据

        Args:
            format_type: 导出格式，支持 "csv", "json", "excel"

        Returns:
            bool: 导出是否成功
        """
        try:
            if self.current_kdata is None or self.current_kdata.empty:
                QMessageBox.warning(self, "提示", "当前无数据可导出！")
                return False

            # 准备导出数据
            export_data = self.current_kdata.copy()

            # 添加指标数据（如果有）
            if hasattr(self, 'active_indicators') and self.active_indicators:
                for indicator in self.active_indicators:
                    name = indicator.get('name', '')
                    if name and hasattr(self, f'_indicator_{name.lower()}_data'):
                        indicator_data = getattr(
                            self, f'_indicator_{name.lower()}_data')
                        if isinstance(indicator_data, dict):
                            for key, series in indicator_data.items():
                                export_data[f"{name}_{key}"] = series
                        else:
                            export_data[name] = indicator_data

            # 根据格式选择文件对话框
            if format_type == "csv":
                file_path, _ = QFileDialog.getSaveFileName(
                    self, "导出CSV数据", "", "CSV Files (*.csv)")
                if file_path:
                    export_data.to_csv(file_path, index=True,
                                       encoding='utf-8-sig')
            elif format_type == "json":
                file_path, _ = QFileDialog.getSaveFileName(
                    self, "导出JSON数据", "", "JSON Files (*.json)")
                if file_path:
                    export_data.to_json(
                        file_path, orient='index', date_format='iso')
            elif format_type == "excel":
                file_path, _ = QFileDialog.getSaveFileName(
                    self, "导出Excel数据", "", "Excel Files (*.xlsx)")
                if file_path:
                    export_data.to_excel(file_path, index=True)
            else:
                QMessageBox.warning(self, "错误", f"不支持的导出格式: {format_type}")
                return False

            if file_path:
                logger.info(f"数据已导出到: {file_path}")
                return True
            return False

        except Exception as e:
            logger.error(f"导出数据失败: {str(e)}")
            show_user_error(self, "错误", e, context='导出失败:', level='critical')
            return False

    def export_signals_data(self) -> bool:
        """导出信号数据

        Returns:
            bool: 导出是否成功
        """
        try:
            if not hasattr(self, 'current_signals') or not self.current_signals:
                QMessageBox.warning(self, "提示", "当前无信号数据可导出！")
                return False

            file_path, _ = QFileDialog.getSaveFileName(
                self, "导出信号数据", "", "CSV Files (*.csv);;JSON Files (*.json)")

            if not file_path:
                return False

            signals_df = pd.DataFrame(self.current_signals)

            if file_path.endswith('.csv'):
                signals_df.to_csv(file_path, index=False, encoding='utf-8-sig')
            elif file_path.endswith('.json'):
                signals_df.to_json(file_path, orient='records', date_format='iso')
            else:
                QMessageBox.warning(self,"错误","不支持的导出扩展名,未写文件"); return False
            import os as _os
            if not (_os.path.isfile(file_path) and _os.path.getsize(file_path)>0):
                return False
            logger.info(f"信号数据已导出到: {file_path}")
            return True

        except Exception as e:
            logger.error(f"导出信号数据失败: {str(e)}")
            show_user_error(self, "错误", e, context='导出信号数据失败:', level='critical')
            return False

    def export_pattern_data(self) -> bool:
        """导出形态数据

        Returns:
            bool: 导出是否成功
        """
        try:
            if not hasattr(self, '_pattern_info') or not self._pattern_info:
                QMessageBox.warning(self, "提示", "当前无形态数据可导出！")
                return False

            file_path, _ = QFileDialog.getSaveFileName(
                self, "导出形态数据", "", "CSV Files (*.csv);;JSON Files (*.json)")

            if not file_path:
                return False

            # 将形态信息转换为DataFrame
            pattern_data = []
            for idx, info in self._pattern_info.items():
                pattern_data.append({
                    'index': idx,
                    'pattern_name': info.get('pattern_name', ''),
                    'signal': info.get('signal', ''),
                    'signal_cn': info.get('signal_cn', ''),
                    'confidence': info.get('confidence', 0),
                    'price': info.get('price', 0),
                    'datetime': info.get('datetime', '')
                })

            patterns_df = pd.DataFrame(pattern_data)

            if file_path.endswith('.csv'):
                patterns_df.to_csv(file_path, index=False, encoding='utf-8-sig')
            elif file_path.endswith('.json'):
                patterns_df.to_json(file_path, orient='records', date_format='iso')
            else:
                QMessageBox.warning(self,"错误","不支持的导出扩展名,未写文件"); return False
            import os as _os
            if not (_os.path.isfile(file_path) and _os.path.getsize(file_path)>0):
                return False
            logger.info(f"形态数据已导出到: {file_path}")
            return True

        except Exception as e:
            logger.error(f"导出形态数据失败: {str(e)}")
            show_user_error(self, "错误", e, context='导出形态数据失败:', level='critical')
            return False

    def save_chart_as_template(self) -> bool:
        """保存图表为模板

        Returns:
            bool: 保存是否成功
        """
        try:
            file_path, _ = QFileDialog.getSaveFileName(
                self, "保存图表模板", "", "Template Files (*.json)")

            if not file_path:
                return False

            # 收集图表配置信息
            template_data = {
                'chart_type': getattr(self, 'chart_type', 'candlestick'),
                'period': getattr(self, 'current_period', 'D'),
                'indicators': getattr(self, 'active_indicators', []),
                'theme': self.theme_manager.get_current_theme_name() if hasattr(self, 'theme_manager') else 'default',
                'zoom_level': getattr(self, '_zoom_level', 1.0),
                'crosshair_enabled': getattr(self, 'crosshair_enabled', True),
                'style_config': self._get_chart_style() if hasattr(self, '_get_chart_style') else {}
            }

            with open(file_path, 'w', encoding='utf-8') as f:
                json.dump(template_data, f, indent=2, ensure_ascii=False)

            logger.info(f"图表模板已保存到: {file_path}")
            return True

        except Exception as e:
            logger.error(f"保存图表模板失败: {str(e)}")
            show_user_error(self, "错误", e, context='保存模板失败:', level='critical')
            return False

    def load_chart_template(self) -> bool:
        """加载图表模板(iter223B 两阶段:先全量校验后应用,失败回滚)。

        strict+capped 解析(重复键/NaN 拒绝);未知字段拒绝;
        未消费字段(theme 无管理器/style_config 无 setter)明示
        部分应用,不报全成功;应用/重绘失败状态不变。
        """
        try:
            file_path, _ = QFileDialog.getOpenFileName(
                self, "加载图表模板", "", "Template Files (*.json)")

            if not file_path:
                return False

            from core.strict_json import strict_json_load_file as _sjf223
            template_data = _sjf223(file_path, 1024 * 1024)

            if not isinstance(template_data, dict):
                QMessageBox.warning(self, "错误", "模板格式非法"); return False
            _known = {'chart_type', 'period', 'indicators', 'theme',
                      'zoom_level', 'crosshair_enabled', 'style_config'}
            _unknown = set(template_data) - _known
            if _unknown:
                QMessageBox.warning(
                    self, "错误",
                    f"模板含未知字段拒绝加载: {sorted(_unknown)}")
                return False

            # ---- 阶段一:全量校验,暂存不落状态 ----
            import copy as _copy223, math as _m223
            _staged = {}
            _unapplied = []
            if 'chart_type' in template_data:
                _v = template_data['chart_type']
                if not isinstance(_v, str) or not _v.strip():
                    QMessageBox.warning(self, "错误", "模板图表类型非法"); return False
                _staged['chart_type'] = _v
            if 'period' in template_data:
                if template_data['period'] not in ('1m', '5m', '15m', '30m', '60m', 'D', 'W', 'M', 'daily', 'weekly', 'monthly'):
                    QMessageBox.warning(self, "错误", "模板周期非法"); return False
                _staged['current_period'] = template_data['period']
            if 'indicators' in template_data:
                _inds = template_data['indicators']
                if not isinstance(_inds, list) or any(
                        not (isinstance(_i, str) and _i.strip())
                        and not isinstance(_i, dict) for _i in _inds):
                    QMessageBox.warning(self, "错误", "模板指标非法"); return False
                from core.strict_json import reject_nonfinite_values as _rnf223
                _rnf223(_inds)
                _staged['active_indicators'] = _copy223.deepcopy(_inds)
            if 'theme' in template_data:
                _v = template_data['theme']
                if not isinstance(_v, str) or not _v.strip():
                    QMessageBox.warning(self, "错误", "模板主题非法"); return False
                if hasattr(self, 'theme_manager'):
                    _staged['_theme'] = _v
                else:
                    _unapplied.append('theme(无主题管理器)')
            if 'zoom_level' in template_data:
                _z = template_data['zoom_level']
                if isinstance(_z, bool) or not isinstance(_z, (int, float)) or not _m223.isfinite(_z) or not (0.1 <= _z <= 10):
                    QMessageBox.warning(self, "错误", "模板缩放非法"); return False
                _staged['_zoom_level'] = _z
            if 'crosshair_enabled' in template_data:
                from core.bool_parsing import strict_bool, is_valid_bool_value
                if not is_valid_bool_value(template_data['crosshair_enabled']):
                    QMessageBox.warning(self, "错误", "模板十字线开关非法"); return False
                _staged['crosshair_enabled'] = strict_bool(
                    template_data['crosshair_enabled'])
            if 'style_config' in template_data:
                _v = template_data['style_config']
                if not isinstance(_v, dict):
                    QMessageBox.warning(self, "错误", "模板样式非法"); return False
                from core.strict_json import reject_nonfinite_values as _rnf223b
                _rnf223b(_v)
                if _v:
                    # 无 style setter:暂存备查并明示未应用,不假装生效
                    _staged['_template_style_config'] = _copy223.deepcopy(_v)
                    _unapplied.append('style_config(无样式应用入口)')

            # ---- 阶段二:应用,失败回滚快照 ----
            _attrs = ('chart_type', '_current_chart_type', 'current_period',
                      'active_indicators', '_zoom_level',
                      'crosshair_enabled', '_template_style_config')
            _snapshot = {a: _copy223.deepcopy(getattr(self, a))
                         for a in _attrs if hasattr(self, a)}
            _old_theme = None
            if '_theme' in _staged:
                try:
                    _old_theme = self.theme_manager.get_current_theme_name()
                except Exception:
                    _old_theme = None
            try:
                for _k, _v in _staged.items():
                    if _k == '_theme':
                        _r = self.theme_manager.set_theme(_v)
                        from core.bool_parsing import receipt_ok as _rok223
                        if _r is not None and not _rok223(_r, none_ok=True):
                            raise ValueError(f'主题应用失败: {_v}')
                    elif _k == 'chart_type':
                        self.chart_type = _v
                        self._current_chart_type = _v
                    else:
                        setattr(self, _k, _v)
                if hasattr(self, 'current_kdata') and self.current_kdata is not None:
                    self.update_chart({'kdata': self._get_render_kdata() if hasattr(self, '_get_render_kdata') else self.current_kdata})
            except Exception as _e_apply:
                for _a in _attrs:
                    if _a in _snapshot:
                        setattr(self, _a, _snapshot[_a])
                    elif hasattr(self, _a):
                        delattr(self, _a)
                if _old_theme is not None:
                    try:
                        self.theme_manager.set_theme(_old_theme)
                    except Exception:
                        pass
                logger.error(f"图表模板应用失败已回滚: {_e_apply}")
                show_user_error(self, "错误", _e_apply,
                                context='模板应用失败(已回滚):',
                                level='critical')
                return False

            if _unapplied:
                QMessageBox.warning(
                    self, "部分应用",
                    "模板已部分应用,以下字段未应用: "
                    + ", ".join(_unapplied))
            logger.info(f"图表模板已加载: {file_path}")
            return True

        except Exception as e:
            logger.error(f"加载图表模板失败: {str(e)}")
            show_user_error(self, "错误", e, context='加载模板失败:', level='critical')
            return False

    def export_chart_report(self) -> bool:
        """导出图表分析报告

        Returns:
            bool: 导出是否成功
        """
        try:
            if self.current_kdata is None or self.current_kdata.empty:
                QMessageBox.warning(self, "提示", "当前无数据可生成报告！")
                return False

            file_path, _ = QFileDialog.getSaveFileName(
                self, "导出分析报告", "", "HTML Files (*.html);;PDF Files (*.pdf)")

            if not file_path:
                return False

            # 生成报告数据
            report_data = self._generate_chart_report_data()

            if file_path.endswith('.html'):
                self._export_html_report(file_path, report_data)
            elif file_path.endswith('.pdf'):
                QMessageBox.warning(self,"提示","PDF导出未实现,请选HTML导出")
                return False
            else:
                QMessageBox.warning(self,"错误","不支持的导出扩展名,未写文件"); return False
            import os as _os
            if not (_os.path.isfile(file_path) and _os.path.getsize(file_path)>0):
                return False
            logger.info(f"分析报告已导出到: {file_path}")
            return True

        except Exception as e:
            logger.error(f"导出分析报告失败: {str(e)}")
            show_user_error(self, "错误", e, context='导出报告失败:', level='critical')
            return False

    def _generate_chart_report_data(self) -> dict:
        """生成图表报告数据"""
        try:
            kdata = self.current_kdata
            report_data = {
                'basic_info': {
                    'period': getattr(self, 'current_period', 'D'),
                    'total_bars': len(kdata),
                    'date_range': f"{kdata.index[0]} 至 {kdata.index[-1]}",
                    'price_range': f"{kdata['low'].min():.2f} - {kdata['high'].max():.2f}"
                },
                'price_statistics': {
                    'open_avg': kdata['open'].mean(),
                    'close_avg': kdata['close'].mean(),
                    'high_max': kdata['high'].max(),
                    'low_min': kdata['low'].min(),
                    'volume_avg': kdata['volume'].mean() if 'volume' in kdata.columns else 0
                },
                'indicators': [],
                'signals': getattr(self, 'current_signals', []),
                'patterns': getattr(self, '_pattern_info', {})
            }

            # 添加指标信息
            if hasattr(self, 'active_indicators'):
                for indicator in self.active_indicators:
                    report_data['indicators'].append({
                        'name': indicator.get('name', ''),
                        'params': indicator.get('params', {}),
                        'group': indicator.get('group', '')
                    })

            return report_data

        except Exception as e:
            logger.error(f"生成报告数据失败: {str(e)}")
            return {}

    def _export_html_report(self, file_path: str, report_data: dict):
        """导出HTML格式报告"""
        html_content = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="utf-8">
            <title>图表分析报告</title>
            <style>
                body {{ font-family: Arial, sans-serif; margin: 20px; }}
                .header {{ background-color: #f0f0f0; padding: 10px; }}
                .section {{ margin: 20px 0; }}
                table {{ border-collapse: collapse; width: 100%; }}
                th, td {{ border: 1px solid #ddd; padding: 8px; text-align: left; }}
                th {{ background-color: #f2f2f2; }}
            </style>
        </head>
        <body>
            <div class="header">
                <h1>图表分析报告</h1>
                <p>生成时间: {pd.Timestamp.now().strftime('%Y-%m-%d %H:%M:%S')}</p>
            </div>
            
            <div class="section">
                <h2>基本信息</h2>
                <p>周期: {report_data['basic_info']['period']}</p>
                <p>K线数量: {report_data['basic_info']['total_bars']}</p>
                <p>时间范围: {report_data['basic_info']['date_range']}</p>
                <p>价格范围: {report_data['basic_info']['price_range']}</p>
            </div>
            
            <div class="section">
                <h2>价格统计</h2>
                <table>
                    <tr><th>指标</th><th>数值</th></tr>
                    <tr><td>平均开盘价</td><td>{report_data['price_statistics']['open_avg']:.2f}</td></tr>
                    <tr><td>平均收盘价</td><td>{report_data['price_statistics']['close_avg']:.2f}</td></tr>
                    <tr><td>最高价</td><td>{report_data['price_statistics']['high_max']:.2f}</td></tr>
                    <tr><td>最低价</td><td>{report_data['price_statistics']['low_min']:.2f}</td></tr>
                    <tr><td>平均成交量</td><td>{report_data['price_statistics']['volume_avg']:.0f}</td></tr>
                </table>
            </div>
            
            <div class="section">
                <h2>技术指标</h2>
                <ul>
                    {"".join([f"<li>{__import__('html').escape(str(ind['name']))} - {__import__('html').escape(str(ind['params']))}</li>" for ind in report_data['indicators']])}
                </ul>
            </div>
            
            <div class="section">
                <h2>信号统计</h2>
                <p>信号总数: {len(report_data['signals'])}</p>
            </div>
        </body>
        </html>
        """

        with open(file_path, 'w', encoding='utf-8') as f:
            f.write(html_content)

    def _export_pdf_report(self, file_path: str, report_data: dict):
        """导出PDF格式报告"""
        # 这里可以使用reportlab或其他PDF库生成PDF
        # 为简化，先转换为HTML再保存
        html_path = file_path.replace('.pdf', '_temp.html')
        self._export_html_report(html_path, report_data)

        # 提示用户使用浏览器打印为PDF
        QMessageBox.information(self, "提示",
                                f"已生成HTML报告: {html_path}\n"
                                "请使用浏览器打开并打印为PDF格式。")
