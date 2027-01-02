import pandas as pd
import numpy as np
from typing import Dict, List, Optional, Union
from datetime import datetime
from reportlab.lib import colors
from reportlab.lib.pagesizes import letter, A4
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, Image
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import inch, cm
from reportlab.graphics.shapes import Drawing, Line
from reportlab.graphics.charts.barcharts import VerticalBarChart
from reportlab.graphics.charts.linecharts import HorizontalLineChart
from reportlab.graphics.charts.piecharts import Pie
import os
import matplotlib.pyplot as plt
import seaborn as sns
from jinja2 import Environment, FileSystemLoader
import plotly.graph_objects as go
from plotly.subplots import make_subplots
import plotly.express as px
from loguru import logger


class RiskExporter:
    """风险报告导出器"""

    def __init__(self, output_dir: str = "reports"):
        """
        初始化风险报告导出器

        Args:
            output_dir: 输出目录路径
        """
        self.output_dir = output_dir
        self.template_dir = os.path.join(
            os.path.dirname(__file__), "templates")
        self._setup_logging()

    def _setup_logging(self):
        """设置日志"""
        # Loguru配置在core.loguru_config中统一管理
        self.logger = logger.bind(module=self.__class__.__name__)

    def export_report(self, risk_report: Dict, format: str = "excel") -> str:
        """
        导出风险报告

        Args:
            risk_report: 风险报告数据
            format: 导出格式，支持 "excel", "pdf", "csv", "html"

        Returns:
            str: 导出文件路径
        """
        try:
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            filename = f"risk_report_{timestamp}"

            if format.lower() == "excel":
                return self._export_to_excel(risk_report, filename)
            elif format.lower() == "pdf":
                return self._export_to_pdf(risk_report, filename)
            elif format.lower() == "csv":
                return self._export_to_csv(risk_report, filename)
            elif format.lower() == "html":
                return self._export_to_html(risk_report, filename)
            else:
                raise ValueError(f"不支持的导出格式: {format}")
        except Exception as e:
            self.logger.error(f"导出风险报告失败: {str(e)}")
            raise

    @staticmethod
    def _capped_rows(value, cap=10000):
        """islice cap+1 探截断:生成器/大迭代器不得先 list 全量物化
        再截断(cap10000 却消费20000)。返回 (rows, truncated)。"""
        from itertools import islice as _islice
        if value is None:
            return [], False
        if isinstance(value, (str, bytes, dict)):
            raise ValueError('导出行数据须为行迭代器,拒绝字符串/dict逐字逐键物化')
        if isinstance(value, pd.DataFrame):
            _head = value.head(cap + 1)
            return _head.head(cap).to_dict('records'), len(_head) > cap
        rows = list(_islice(iter(value), cap + 1))
        return rows[:cap], len(rows) > cap

    # iter213:图表数据上限/数值域——无上限物化、负值NaN进饼图
    _CHART_MAX_PAIRS = 1000
    _CHART_MAX_POINTS = 10000

    def _chart_note(self, chart, dropped=0, truncated=False):
        """图表剔除/截断披露:记last_chart_degraded并返注解文本。"""
        if not dropped and not truncated:
            return None
        _note = f"{chart}:剔除{dropped}个非法值" + (",已截断" if truncated else "")
        _lst = getattr(self, 'last_chart_degraded', None)
        if not isinstance(_lst, list):
            _lst = []
            self.last_chart_degraded = _lst
        _lst.append(_note)
        logger.warning(f"风险图表数据降级 {_note}")
        return _note

    @classmethod
    def _chart_pairs(cls, mapping, nonnegative=False):
        """dict->(labels,values,dropped,truncated):islice限量不全量
        物化,非有限/bool/字符串/负值(饼图)剔除计数。"""
        import math as _m213
        from itertools import islice as _islice213
        labels, values, dropped = [], [], 0
        if not isinstance(mapping, dict):
            return labels, values, 1 if mapping is not None else 0, False
        _items = list(_islice213(mapping.items(), cls._CHART_MAX_PAIRS + 1))
        truncated = len(_items) > cls._CHART_MAX_PAIRS
        for _k, _v in _items[:cls._CHART_MAX_PAIRS]:
            if isinstance(_v, bool) or not isinstance(_v, (int, float)) \
                    or not _m213.isfinite(float(_v)) \
                    or (nonnegative and float(_v) < 0):
                dropped += 1
                continue
            labels.append(str(_k)[:200])
            values.append(float(_v))
        return labels, values, dropped, truncated

    @classmethod
    def _chart_series(cls, history):
        """history{dates,values}->(x,y,dropped,truncated):走
        _capped_rows限量,非有限y剔除,长度不一致按短边截。"""
        import math as _m213
        if not isinstance(history, dict):
            return [], [], 1 if history is not None else 0, False
        _dates, _dt = cls._capped_rows(history.get('dates') or [],
                                       cls._CHART_MAX_POINTS)
        _vals, _vt = cls._capped_rows(history.get('values') or [],
                                      cls._CHART_MAX_POINTS)
        dropped = abs(len(_dates) - len(_vals))
        x, y = [], []
        for _d, _v in zip(_dates, _vals):
            if isinstance(_v, bool) or not isinstance(_v, (int, float)) \
                    or not _m213.isfinite(float(_v)):
                dropped += 1
                continue
            x.append(str(_d)[:200] if not isinstance(_d, (int, float)) else _d)
            y.append(float(_v))
        return x, y, dropped, bool(_dt or _vt)

    @staticmethod
    def _chart_layout(fig, title, note=None, **kw):
        fig.update_layout(title=title, height=400, **kw)
        if note:
            fig.add_annotation(text=note, xref='paper', yref='paper',
                               x=0, y=1.08, showarrow=False)
        return fig.to_html(full_html=False)

    @staticmethod
    def _risk_rows(risk_report):
        import math
        specs=[('VaR(95%)','var_95',5.0,'%','high'),('最大回撤','max_drawdown',15.0,'%','high'),
               ('波动率','volatility',20.0,'%','high'),('夏普比率','sharpe_ratio',1.0,'','low'),
               ('Beta系数','beta',1.0,'','beta'),('仓位风险','position_risk',70.0,'%','high'),
               ('市场风险','market_risk',60.0,'%','high'),('流动性风险','liquidity_risk',40.0,'%','high')]
        rows=[]
        for name,key,thr,unit,kind in specs:
            _raw=risk_report.get(key)
            try: v=float(_raw) if not isinstance(_raw,(bool,str)) else None
            except Exception: v=None
            if v is not None and kind=='high' and v<0: v=None
            if v is not None and unit=='%' and v>100: v=None
            if v is None or not math.isfinite(v):
                rows.append([name,'无数据','未知',f'{thr}{unit}','无数据']); continue
            if kind=='high': level,status=('低','正常') if v<=thr*0.7 else ('中等','关注') if v<=thr else ('高','超阈值')
            elif kind=='low': level,status=('良好','优秀') if v>=thr else ('中等','关注') if v>=0 else ('差','负收益风险')
            else:
                d=abs(v-1.0); level,status=('中性','正常') if d<=0.2 else ('偏离','关注') if d<=0.5 else ('高偏离','超阈值')
            rows.append([name,f'{v:.2f}{unit}',level,f'{thr}{unit}',status])
        return rows
    def _export_to_excel(self, risk_report: Dict, filename: str) -> str:
        """导出为Excel格式"""
        try:
            import openpyxl
            from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
            from openpyxl.utils.dataframe import dataframe_to_rows

            output_path = os.path.join(self.output_dir, f"{filename}.xlsx")
            os.makedirs(self.output_dir, exist_ok=True)

            def _xl(v):
                # 公式注入转义:= + - @ 前缀加单引号,不得成活公式
                if isinstance(v, str) and v[:1] in ('=', '+', '-', '@', '\t', '\r'):
                    return "'" + v
                return v
            wb = openpyxl.Workbook()
            wb.remove(wb.active)  # 删除默认工作表

            # 创建风险概览工作表
            ws_overview = wb.create_sheet("风险概览")

            # 添加标题
            ws_overview['A1'] = "FactorWeave-Quant 风险报告"
            ws_overview['A1'].font = Font(size=16, bold=True)
            ws_overview['A2'] = f"生成时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"

            # 风险指标数据
            risk_data = [["指标名称","当前值","风险等级","阈值","状态"]] + self._risk_rows(risk_report)

            # 添加数据到工作表
            for i, row in enumerate(risk_data, start=4):
                for j, value in enumerate(row, start=1):
                    cell = ws_overview.cell(row=i, column=j, value=_xl(value))
                    if i == 4:  # 表头
                        cell.font = Font(bold=True, color="FFFFFF")
                        cell.fill = PatternFill(start_color="366092", end_color="366092", fill_type="solid")
                        cell.alignment = Alignment(horizontal="center")

            # 设置列宽
            ws_overview.column_dimensions['A'].width = 15
            ws_overview.column_dimensions['B'].width = 12
            ws_overview.column_dimensions['C'].width = 12
            ws_overview.column_dimensions['D'].width = 10
            ws_overview.column_dimensions['E'].width = 10

            # 创建历史数据工作表（如果有历史数据）
            if 'historical_data' in risk_report:
                ws_history = wb.create_sheet("历史趋势")
                _hist, _hist_trunc = self._capped_rows(risk_report['historical_data'])
                if _hist_trunc:
                    logger.warning("历史数据超上限,截断10000行导出")
                history_df = pd.DataFrame(_hist)

                # 添加表头
                for c_idx, column in enumerate(history_df.columns, 1):
                    cell = ws_history.cell(row=1, column=c_idx, value=_xl(column))
                    cell.font = Font(bold=True)

                # 添加数据
                for r_idx, row in enumerate(history_df.values, 2):
                    for c_idx, value in enumerate(row, 1):
                        ws_history.cell(row=r_idx, column=c_idx, value=_xl(value))

            # 创建告警记录工作表（如果有告警数据）
            if 'alerts' in risk_report:
                ws_alerts = wb.create_sheet("告警记录")
                alerts_data = [
                    ["时间", "规则名称", "风险类型", "告警级别", "消息"],
                ]

                _alerts, _alerts_trunc = self._capped_rows(risk_report['alerts'])
                if _alerts_trunc:
                    logger.warning("告警超上限,截断10000行导出")
                for alert in _alerts:
                    alerts_data.append([
                        alert.get('created_at', ''),
                        alert.get('rule_name', ''),
                        alert.get('metric_name', ''),
                        alert.get('alert_level', ''),
                        alert.get('message', '')
                    ])

                for i, row in enumerate(alerts_data, start=1):
                    for j, value in enumerate(row, start=1):
                        cell = ws_alerts.cell(row=i, column=j, value=_xl(value))
                        if i == 1:  # 表头
                            cell.font = Font(bold=True)

            # 保存文件
            wb.save(output_path)
            logger.info(f"风险报告已导出到Excel: {output_path}")
            return output_path

        except Exception as e:
            logger.error(f"导出Excel失败: {e}")
            raise

    def _export_to_pdf(self, risk_report: Dict, filename: str) -> str:
        """导出为PDF格式"""
        try:
            from reportlab.lib.pagesizes import A4
            from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
            from reportlab.lib.styles import getSampleStyleSheet
            from reportlab.lib import colors
            from reportlab.lib.units import inch

            output_path = os.path.join(self.output_dir, f"{filename}.pdf")
            os.makedirs(self.output_dir, exist_ok=True)

            doc = SimpleDocTemplate(output_path, pagesize=A4)
            styles = getSampleStyleSheet()
            story = []

            # 标题
            title = Paragraph("FactorWeave-Quant 风险报告", styles['Title'])
            story.append(title)
            story.append(Spacer(1, 12))

            # 生成时间
            timestamp = Paragraph(f"生成时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}", styles['Normal'])
            story.append(timestamp)
            story.append(Spacer(1, 12))

            # 风险概览表格
            risk_data = [["指标名称","当前值","风险等级","阈值","状态"]] + self._risk_rows(risk_report)  # 全量,不静默截断

            table = Table(risk_data)
            table.setStyle(TableStyle([
                ('BACKGROUND', (0, 0), (-1, 0), colors.grey),
                ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
                ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
                ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
                ('FONTSIZE', (0, 0), (-1, 0), 14),
                ('BOTTOMPADDING', (0, 0), (-1, 0), 12),
                ('BACKGROUND', (0, 1), (-1, -1), colors.beige),
                ('GRID', (0, 0), (-1, -1), 1, colors.black)
            ]))

            story.append(table)
            story.append(Spacer(1, 12))

            # 添加告警信息（如果有）
            _pdf_alerts, _pdf_trunc = (self._capped_rows(risk_report['alerts'], 20)
                                       if 'alerts' in risk_report else ([], False))
            if _pdf_alerts:
                alert_title = Paragraph("风险告警", styles['Heading2'])
                story.append(alert_title)
                story.append(Spacer(1, 6))

                if _pdf_trunc:
                    story.append(Paragraph("告警超过20条,以下显示前20条(已截断)", styles['Normal']))
                for alert in _pdf_alerts:
                    import html as _html; alert_text = f"• {_html.escape(str(alert.get('message', '')))}"
                    alert_para = Paragraph(alert_text, styles['Normal'])
                    story.append(alert_para)

            # 构建PDF
            doc.build(story)
            logger.info(f"风险报告已导出到PDF: {output_path}")
            return output_path

        except Exception as e:
            logger.error(f"导出PDF失败: {e}")
            raise

    def _export_to_csv(self, risk_report: Dict, filename: str) -> str:
        """导出为CSV格式"""
        try:
            output_path = os.path.join(self.output_dir, f"{filename}.csv")
            os.makedirs(self.output_dir, exist_ok=True)

            # 创建风险指标DataFrame
            _rows=self._risk_rows(risk_report)
            risk_data={'指标名称':[r[0] for r in _rows],'当前值':[r[1] for r in _rows],'风险等级':[r[2] for r in _rows],'阈值':[r[3] for r in _rows],'状态':[r[4] for r in _rows]}

            df = pd.DataFrame(risk_data)
            df.to_csv(output_path, index=False, encoding='utf-8-sig')

            logger.info(f"风险报告已导出到CSV: {output_path}")
            return output_path

        except Exception as e:
            logger.error(f"导出CSV失败: {e}")
            raise

    def _export_to_html(self, risk_report: Dict, filename: str) -> str:
        """导出为HTML格式"""
        try:
            output_path = os.path.join(self.output_dir, f"{filename}.html")
            os.makedirs(self.output_dir, exist_ok=True)

            html_content = f"""
            <!DOCTYPE html>
            <html lang="zh-CN">
            <head>
                <meta charset="UTF-8">
                <meta name="viewport" content="width=device-width, initial-scale=1.0">
                <title>FactorWeave-Quant 风险报告</title>
                <style>
                    body {{ font-family: 'Microsoft YaHei', Arial, sans-serif; margin: 20px; }}
                    .header {{ background: #2c3e50; color: white; padding: 20px; border-radius: 5px; margin-bottom: 20px; }}
                    .header h1 {{ margin: 0; }}
                    .timestamp {{ color: #bdc3c7; margin-top: 10px; }}
                    table {{ width: 100%; border-collapse: collapse; margin-bottom: 20px; }}
                    th, td {{ border: 1px solid #ddd; padding: 12px; text-align: left; }}
                    th {{ background-color: #34495e; color: white; }}
                    tr:nth-child(even) {{ background-color: #f2f2f2; }}
                    .status-normal {{ color: #27ae60; font-weight: bold; }}
                    .status-excellent {{ color: #2ecc71; font-weight: bold; }}
                    .alert-section {{ background: #fff3cd; border: 1px solid #ffeaa7; padding: 15px; border-radius: 5px; margin-top: 20px; }}
                    .alert-item {{ margin: 5px 0; }}
                </style>
            </head>
            <body>
                <div class="header">
                    <h1>FactorWeave-Quant 风险报告</h1>
                    <div class="timestamp">生成时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}</div>
                </div>

                <h2>风险指标概览</h2>
                <table>
                    <thead>
                        <tr>
                            <th>指标名称</th>
                            <th>当前值</th>
                            <th>风险等级</th>
                            <th>阈值</th>
                            <th>状态</th>
                        </tr>
                    </thead>
                    <tbody>{''.join(f'<tr><td>{r[0]}</td><td>{r[1]}</td><td>{r[2]}</td><td>{r[3]}</td><td>{r[4]}</td></tr>' for r in self._risk_rows(risk_report))}</tbody>
                </table>
            """

            # 添加告警信息（如果有）
            _alerts, _alerts_trunc = (self._capped_rows(risk_report['alerts'])
                                      if 'alerts' in risk_report else ([], False))
            if _alerts:
                html_content += """
                <div class="alert-section">
                    <h3>风险告警</h3>
                """
                if _alerts_trunc:
                    logger.warning("告警超上限,截断10000行导出")
                for alert in _alerts:
                    import html as _html; html_content += f'<div class="alert-item">• {_html.escape(str(alert.get("message", "")))}</div>'
                html_content += "</div>"

            html_content += """
            </body>
            </html>
            """

            with open(output_path, 'w', encoding='utf-8') as f:
                f.write(html_content)

            logger.info(f"风险报告已导出到HTML: {output_path}")
            return output_path

        except Exception as e:
            logger.error(f"导出HTML失败: {e}")
            raise

    def _generate_html_charts(self, risk_report: Dict) -> List[str]:
        """
        生成HTML图表

        Args:
            risk_report: 风险报告数据

        Returns:
            List[str]: 图表HTML代码列表
        """
        charts = []
        self.last_chart_degraded = []
        try:
            # 生成风险指标图表
            charts.append(self._create_risk_indicators_chart(risk_report))

            # 生成市场风险图表
            charts.append(self._create_market_risk_chart(risk_report))

            # 生成行业风险图表
            charts.append(self._create_sector_risk_chart(risk_report))

            # 生成流动性风险图表
            charts.append(self._create_liquidity_risk_chart(risk_report))

            # 生成组合风险图表
            charts.append(self._create_portfolio_risk_chart(risk_report))

            # 生成预警分析图表
            charts.append(self._create_alert_analysis_chart(risk_report))

            return charts

        except Exception as e:
            logger.error(f"生成HTML图表失败: {e}")
            return []

    def _create_risk_indicators_chart(self, risk_report: Dict) -> str:
        """创建风险指标图表"""
        try:
            fig = go.Figure()

            # 添加风险指标柱状图
            _pairs = [('VaR(95%)','var_95'), ('最大回撤','max_drawdown'), ('波动率','volatility'),
                      ('夏普比率','sharpe_ratio'), ('Beta系数','beta')]
            import math as _m
            _present = [(n, float(risk_report[k])) for n, k in _pairs
                        if isinstance(risk_report.get(k),(int,float)) and not isinstance(risk_report.get(k),bool)
                        and _m.isfinite(risk_report[k]) and not (k in ('var_95','max_drawdown','volatility') and not (0<=risk_report[k]<=100))]
            indicators = [n for n, _ in _present]  # 缺失不画0风险
            values = [v for _, v in _present]

            fig.add_trace(go.Bar(
                x=indicators,
                y=values,
                marker_color='rgb(55, 83, 109)'
            ))

            fig.update_layout(
                title='风险指标概览',
                xaxis_title='指标',
                yaxis_title='数值',
                height=400
            )

            return fig.to_html(full_html=False)

        except Exception as e:
            logger.error(f"创建风险指标图表失败: {e}")
            return ""


    def _create_market_risk_chart(self, risk_report: Dict) -> str:
        """创建市场风险图表"""
        try:
            fig = go.Figure()
            _note = None
            if 'market_risk_history' in risk_report:
                _x, _y, _dropped, _trunc = self._chart_series(
                    risk_report['market_risk_history'])
                _note = self._chart_note('market_risk', _dropped, _trunc)
                fig.add_trace(go.Scatter(x=_x, y=_y, mode='lines+markers',
                                         name='市场风险'))
            return self._chart_layout(fig, '市场风险趋势', _note,
                                      xaxis_title='日期', yaxis_title='风险值')
        except Exception as e:
            logger.error(f"创建市场风险图表失败: {e}")
            return ""

    def _create_sector_risk_chart(self, risk_report: Dict) -> str:
        """创建行业风险图表(饼图值须非负有限)"""
        try:
            fig = go.Figure()
            _note = None
            if 'sector_risk' in risk_report:
                _labels, _values, _dropped, _trunc = self._chart_pairs(
                    risk_report['sector_risk'], nonnegative=True)
                _note = self._chart_note('sector_risk', _dropped, _trunc)
                if _values and sum(_values) > 0:
                    fig.add_trace(go.Pie(labels=_labels, values=_values,
                                         hole=0.3))
                elif _values:
                    _note = self._chart_note('sector_risk_all_zero', 1, False) or _note
            return self._chart_layout(fig, '行业风险分布', _note)
        except Exception as e:
            logger.error(f"创建行业风险图表失败: {e}")
            return ""

    def _create_liquidity_risk_chart(self, risk_report: Dict) -> str:
        """创建流动性风险图表"""
        try:
            fig = go.Figure()
            _note = None
            if 'liquidity_risk_history' in risk_report:
                _x, _y, _dropped, _trunc = self._chart_series(
                    risk_report['liquidity_risk_history'])
                _note = self._chart_note('liquidity_risk', _dropped, _trunc)
                fig.add_trace(go.Scatter(x=_x, y=_y, mode='lines+markers',
                                         name='流动性风险'))
            return self._chart_layout(fig, '流动性风险趋势', _note,
                                      xaxis_title='日期', yaxis_title='风险值')
        except Exception as e:
            logger.error(f"创建流动性风险图表失败: {e}")
            return ""

    def _create_portfolio_risk_chart(self, risk_report: Dict) -> str:
        """创建组合风险图表"""
        try:
            fig = go.Figure()
            _note = None
            if 'portfolio_risk' in risk_report:
                _labels, _values, _dropped, _trunc = self._chart_pairs(
                    risk_report['portfolio_risk'])
                _note = self._chart_note('portfolio_risk', _dropped, _trunc)
                fig.add_trace(go.Bar(x=_labels, y=_values,
                                     marker_color='rgb(55, 83, 109)'))
            return self._chart_layout(fig, '组合风险分布', _note,
                                      xaxis_title='资产', yaxis_title='风险值')
        except Exception as e:
            logger.error(f"创建组合风险图表失败: {e}")
            return ""

    def _create_alert_analysis_chart(self, risk_report: Dict) -> str:
        """创建预警分析图表(alerts走_capped_rows限量)"""
        try:
            fig = go.Figure()
            _note = None
            if 'alerts' in risk_report:
                _alerts, _trunc = self._capped_rows(risk_report['alerts'])
                alert_levels = {}
                _dropped = 0
                for alert in _alerts:
                    if not isinstance(alert, dict):
                        _dropped += 1
                        continue
                    _lvl = alert.get('alert_level', 'info')
                    if not isinstance(_lvl, (str, int)) or isinstance(_lvl, bool):
                        _dropped += 1
                        continue
                    _lvl = str(_lvl)[:200]
                    if _lvl not in alert_levels and len(alert_levels) >= self._CHART_MAX_PAIRS:
                        _dropped += 1
                        continue
                    alert_levels[_lvl] = alert_levels.get(_lvl, 0) + 1
                _note = self._chart_note('alerts', _dropped, _trunc)
                fig.add_trace(go.Bar(x=list(alert_levels.keys()),
                                     y=list(alert_levels.values()),
                                     marker_color='rgb(55, 83, 109)'))
            return self._chart_layout(fig, '预警级别分布', _note,
                                      xaxis_title='预警级别', yaxis_title='数量')
        except Exception as e:
            logger.error(f"创建预警分析图表失败: {e}")
            return ""
