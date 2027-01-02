from loguru import logger
"""
数据模型转换器

提供数据模型的格式转换功能，包括：
- 财务报表数据转换器
- 宏观经济数据转换器
- 数据验证和格式化
- DuckDB记录转换

作者: FactorWeave-Quant团队
版本: 1.0
"""

import pandas as pd
from typing import Dict, Any, List, Tuple, Optional, Union
from datetime import datetime, date
from decimal import Decimal, InvalidOperation
import json
import copy as _copy

from .enhanced_models import (
    FinancialStatement, MacroEconomicData, ReportType,
    calculate_financial_ratios
)


class DataValidationError(Exception):
    """数据验证错误"""
    pass

class ConversionBatchResult(list):
    """批量转换结果:list兼容,附partial/failed披露(失败不静默吞)。"""
    def __init__(self, items=(), *, errors=(), total=None):
        super().__init__(items)
        self.errors = list(errors)
        self.failed = len(self.errors)
        self.succeeded = len(self)
        self.total = total if total is not None else self.succeeded + self.failed
        self.partial = self.failed > 0 and self.succeeded > 0
        self.all_failed = self.failed > 0 and self.succeeded == 0
    def disclosure(self):
        return {'total': self.total, 'succeeded': self.succeeded,
                'failed': self.failed, 'partial': self.partial,
                'all_failed': self.all_failed, 'errors': list(self.errors)}

_IDENTITY_FIELDS213 = frozenset(
    ('code', 'symbol', 'stock_code', 'ts_code', 'ticker'))


def _alias_values_equal(old_field, new_field, a, b):
    """别名等值严判:bool/int 混淆(True==1)不算相等;身份别名按
    标的等价互核(600000 与 600000.SH 等价,异票冲突);数值 int/float
    同值可等,字符串与数值不等。"""
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if old_field in _IDENTITY_FIELDS213 and new_field in _IDENTITY_FIELDS213:
        if not isinstance(a, str) or not isinstance(b, str):
            return False
        try:
            from core.symbol_identity import identity_conflict as _ic213
            return not _ic213([a, b])
        except Exception:
            return a.strip().upper() == b.strip().upper()
    if isinstance(a, (int, float, Decimal)) and isinstance(b, (int, float, Decimal)):
        import math as _m213
        return _m213.isfinite(float(a)) and _m213.isfinite(float(b)) \
            and float(a) == float(b)
    return type(a) is type(b) and a == b


def _apply_aliases(data, field_mappings):
    """别名映射:新旧同现且值冲突拒绝,严等值去旧(身份保留带后缀者)。"""
    for old_field, new_field in field_mappings.items():
        if old_field in data:
            if new_field in data:
                if not _alias_values_equal(
                        old_field, new_field, data[old_field], data[new_field]):
                    raise DataValidationError(
                        f"别名冲突: {old_field}={data[old_field]!r} vs {new_field}={data[new_field]!r}")
                # 身份等价时保留信息更全的带后缀/前缀值
                if old_field in _IDENTITY_FIELDS213 \
                        and isinstance(data[old_field], str) \
                        and isinstance(data[new_field], str) \
                        and ('.' in data[old_field] or len(data[old_field]) > len(data[new_field])) \
                        and '.' not in data[new_field]:
                    data[new_field] = data[old_field]
                del data[old_field]
            else:
                data[new_field] = data.pop(old_field)

def _convert_decimal_fields(data, decimal_fields):
    """Decimal转换:bool/NaN/inf/不可解析一律抛错披露,不静默置None。"""
    import math as _m
    for field in decimal_fields:
        if field in data and data[field] is not None:
            _v = data[field]
            if isinstance(_v, bool) or type(_v).__name__ in ('bool_', 'bool'):
                raise DataValidationError(f"字段 {field} bool不得转Decimal: {_v!r}")
            if isinstance(_v, float) and not _m.isfinite(_v):
                raise DataValidationError(f"字段 {field} 非有限(NaN/inf)转换失败: {_v!r}")
            try:
                _dec = Decimal(str(_v))
            except (InvalidOperation, ValueError, TypeError) as e:
                raise DataValidationError(f"字段 {field} 无法转Decimal: {_v!r} ({e})")
            if not _dec.is_finite():
                raise DataValidationError(f"字段 {field} 非有限(NaN/inf)转换失败: {_v!r}")
            data[field] = _dec

def _convert_datetime_fields(data, datetime_fields):
    for field in datetime_fields:
        if field in data and data[field] is not None and isinstance(data[field], str):
            try:
                data[field] = datetime.fromisoformat(data[field])
            except ValueError:
                raise DataValidationError(f"字段 {field} 时间解析失败: {data[field]!r}")

def _convert_plugin_data(data):
    """plugin_specific_data 严格解析:重复键/NaN/Infinity/溢出拒绝,
    直传 dict 递归查非有限并 deepcopy 断活引用,其他类型拒绝。"""
    if 'plugin_specific_data' not in data or data['plugin_specific_data'] is None:
        return
    _raw = data['plugin_specific_data']
    from core.strict_json import strict_json_loads as _sj213, reject_nonfinite_values as _rnf213
    if isinstance(_raw, str):
        if len(_raw) > 1_000_000:
            raise DataValidationError("plugin_specific_data超1MB拒绝物化")
        try:
            _parsed = _sj213(_raw)
        except Exception as e:
            raise DataValidationError(f"plugin_specific_data严格JSON解析失败: {e}")
        if not isinstance(_parsed, dict):
            raise DataValidationError("plugin_specific_data须JSON对象")
        data['plugin_specific_data'] = _parsed
    elif isinstance(_raw, dict):
        try:
            _rnf213(_raw)
        except Exception as e:
            raise DataValidationError(f"plugin_specific_data非有限值拒绝: {e}")
        if any(not isinstance(k, str) for k in _raw):
            raise DataValidationError("plugin_specific_data键须字符串")
        data['plugin_specific_data'] = _copy.deepcopy(_raw)
    else:
        raise DataValidationError(
            f"plugin_specific_data须JSON对象字符串或dict: {type(_raw).__name__}")


_MAX_BATCH_ITEMS213 = 10000


def _bounded_batch_items(data_list, name='data_list'):
    """批量入口容器校验有界:字符串不拆字/dict不拆键/None拒绝,
    generator 有界物化,超限明确抛错不静默截断冒充全量。"""
    if data_list is None or isinstance(data_list, (str, bytes, dict)):
        raise DataValidationError(
            f"{name}须为列表/元组/可迭代批量容器,拒绝{type(data_list).__name__}")
    if isinstance(data_list, (list, tuple)):
        if len(data_list) > _MAX_BATCH_ITEMS213:
            raise DataValidationError(
                f"{name}超批量上限{_MAX_BATCH_ITEMS213}拒绝: {len(data_list)}")
        return list(data_list)
    try:
        import itertools as _it213
        _items = list(_it213.islice(iter(data_list), _MAX_BATCH_ITEMS213 + 1))
    except TypeError:
        raise DataValidationError(
            f"{name}须为列表/元组/可迭代批量容器,拒绝{type(data_list).__name__}")
    if len(_items) > _MAX_BATCH_ITEMS213:
        raise DataValidationError(
            f"{name}超批量上限{_MAX_BATCH_ITEMS213}拒绝")
    return _items

class FinancialStatementConverter:
    """财务报表数据转换器"""

    @staticmethod
    def from_dict(data: Dict[str, Any]) -> FinancialStatement:
        """
        从字典创建财务报表对象

        Args:
            data: 数据字典

        Returns:
            财务报表对象

        Raises:
            DataValidationError: 数据验证失败
        """
        try:
            if not isinstance(data, dict):
                raise DataValidationError("财务报表data须dict")
            data = _copy.deepcopy(data)
            _apply_aliases(data, {'stock_code': 'symbol', 'code': 'symbol', 'ts_code': 'symbol'})
            # 验证必需字段
            required_fields = ['symbol', 'report_date', 'report_type']
            for field in required_fields:
                if field not in data or data[field] is None:
                    raise DataValidationError(f"缺少必需字段: {field}")
            if not isinstance(data['symbol'], str) or not data['symbol'].strip():
                raise DataValidationError(f"symbol须非空字符串: {data['symbol']!r}")
            data['symbol'] = data['symbol'].strip()

            # 处理日期字段
            if isinstance(data.get('report_date'), datetime):
                data['report_date'] = data['report_date'].date()
            if isinstance(data.get('report_date'), str):
                try:
                    data['report_date'] = datetime.fromisoformat(data['report_date']).date()
                except ValueError:
                    # 尝试其他日期格式
                    data['report_date'] = datetime.strptime(data['report_date'], '%Y-%m-%d').date()

            if not isinstance(data.get('report_date'), date):
                raise DataValidationError(f"report_date须日期: {data.get('report_date')!r}")
            from core.future_gate import moment_is_future as _mif221
            if _mif221(data['report_date'], date_only=True):
                raise DataValidationError(f"report_date为未来报告期拒绝: {data['report_date']}")

            # 处理枚举字段
            if isinstance(data.get('report_type'), str):
                try:
                    data['report_type'] = ReportType(data['report_type'])
                except ValueError:
                    # 尝试映射常见的报表类型
                    report_type_mapping = {
                        '年报': ReportType.ANNUAL,
                        '半年报': ReportType.SEMI_ANNUAL,
                        '季报': ReportType.QUARTERLY,
                        '月报': ReportType.MONTHLY,
                        'annual': ReportType.ANNUAL,
                        'ANNUAL': ReportType.ANNUAL,
                        'semi-annual': ReportType.SEMI_ANNUAL,
                        'SEMI_ANNUAL': ReportType.SEMI_ANNUAL,
                        'quarterly': ReportType.QUARTERLY,
                        'QUARTERLY': ReportType.QUARTERLY,
                        'monthly': ReportType.MONTHLY,
                        'MONTHLY': ReportType.MONTHLY
                    }
                    report_type_str = data['report_type'].lower()
                    if report_type_str in report_type_mapping:
                        data['report_type'] = report_type_mapping[report_type_str]
                    else:
                        raise DataValidationError(f"无效的报表类型: {data['report_type']}")

            # 处理字段映射 (兼容不同数据源的字段名)
            field_mappings = {
                'total_revenue': 'operating_revenue',  # 总收入映射到营业收入
                'source': 'data_source',              # source映射到data_source
            }

            _apply_aliases(data, field_mappings)

            # 处理Decimal字段
            decimal_fields = [
                'total_assets', 'current_assets', 'non_current_assets', 'cash_and_equivalents',
                'short_term_investments', 'accounts_receivable', 'inventory', 'prepaid_expenses',
                'fixed_assets', 'intangible_assets', 'goodwill',
                'total_liabilities', 'current_liabilities', 'non_current_liabilities',
                'accounts_payable', 'short_term_debt', 'long_term_debt', 'accrued_expenses',
                'shareholders_equity', 'paid_in_capital', 'retained_earnings',
                'accumulated_other_comprehensive_income',
                'operating_revenue', 'operating_costs', 'gross_profit', 'operating_expenses',
                'selling_expenses', 'admin_expenses', 'rd_expenses', 'financial_expenses',
                'operating_profit', 'non_operating_income', 'non_operating_expenses',
                'profit_before_tax', 'income_tax', 'net_profit', 'net_profit_attributable_to_parent',
                'eps', 'diluted_eps', 'book_value_per_share',
                'operating_cash_flow', 'investing_cash_flow', 'financing_cash_flow',
                'net_cash_flow', 'free_cash_flow', 'cash_from_operations',
                'cash_paid_for_goods', 'cash_paid_to_employees', 'cash_paid_for_taxes',
                'roe', 'roa', 'roic', 'gross_profit_margin', 'operating_profit_margin',
                'net_profit_margin', 'current_ratio', 'quick_ratio', 'debt_to_equity',
                'debt_to_assets', 'interest_coverage', 'asset_turnover', 'inventory_turnover',
                'receivables_turnover', 'revenue_growth', 'profit_growth', 'asset_growth',
                'data_quality_score'
            ]

            _convert_decimal_fields(data, decimal_fields)
            _convert_datetime_fields(data, ['created_at', 'updated_at'])
            _convert_plugin_data(data)

            # 只保留模型字段，未知键（如管理器 period）丢弃而非整条失败
            from dataclasses import fields as _dc_fields
            _allowed = {f.name for f in _dc_fields(FinancialStatement)}
            return FinancialStatement(**{k: v for k, v in data.items() if k in _allowed})

        except Exception as e:
            raise DataValidationError(f"财务报表数据转换失败: {e}")

    @staticmethod
    def to_dict(statement: FinancialStatement) -> Dict[str, Any]:
        """
        转换为字典

        Args:
            statement: 财务报表对象

        Returns:
            数据字典
        """
        return statement.to_dict()

    @staticmethod
    def to_duckdb_record(statement: FinancialStatement) -> Dict[str, Any]:
        """
        转换为DuckDB插入记录

        Args:
            statement: 财务报表对象

        Returns:
            DuckDB插入记录字典
        """
        return {
            'symbol': statement.symbol,
            'report_date': statement.report_date,
            'report_type': statement.report_type.value if statement.report_type else None,
            'report_period': statement.report_period,
            'fiscal_year': statement.fiscal_year,

            # 资产负债表
            'total_assets': statement.total_assets,
            'current_assets': statement.current_assets,
            'non_current_assets': statement.non_current_assets,
            'cash_and_equivalents': statement.cash_and_equivalents,
            'short_term_investments': statement.short_term_investments,
            'accounts_receivable': statement.accounts_receivable,
            'inventory': statement.inventory,
            'prepaid_expenses': statement.prepaid_expenses,
            'fixed_assets': statement.fixed_assets,
            'intangible_assets': statement.intangible_assets,
            'goodwill': statement.goodwill,

            'total_liabilities': statement.total_liabilities,
            'current_liabilities': statement.current_liabilities,
            'non_current_liabilities': statement.non_current_liabilities,
            'accounts_payable': statement.accounts_payable,
            'short_term_debt': statement.short_term_debt,
            'long_term_debt': statement.long_term_debt,
            'accrued_expenses': statement.accrued_expenses,

            'shareholders_equity': statement.shareholders_equity,
            'paid_in_capital': statement.paid_in_capital,
            'retained_earnings': statement.retained_earnings,
            'accumulated_other_comprehensive_income': statement.accumulated_other_comprehensive_income,

            # 利润表
            'operating_revenue': statement.operating_revenue,
            'operating_costs': statement.operating_costs,
            'gross_profit': statement.gross_profit,
            'operating_expenses': statement.operating_expenses,
            'selling_expenses': statement.selling_expenses,
            'admin_expenses': statement.admin_expenses,
            'rd_expenses': statement.rd_expenses,
            'financial_expenses': statement.financial_expenses,
            'operating_profit': statement.operating_profit,
            'non_operating_income': statement.non_operating_income,
            'non_operating_expenses': statement.non_operating_expenses,
            'profit_before_tax': statement.profit_before_tax,
            'income_tax': statement.income_tax,
            'net_profit': statement.net_profit,
            'net_profit_attributable_to_parent': statement.net_profit_attributable_to_parent,

            'eps': statement.eps,
            'diluted_eps': statement.diluted_eps,
            'book_value_per_share': statement.book_value_per_share,

            # 现金流量表
            'operating_cash_flow': statement.operating_cash_flow,
            'investing_cash_flow': statement.investing_cash_flow,
            'financing_cash_flow': statement.financing_cash_flow,
            'net_cash_flow': statement.net_cash_flow,
            'free_cash_flow': statement.free_cash_flow,

            'cash_from_operations': statement.cash_from_operations,
            'cash_paid_for_goods': statement.cash_paid_for_goods,
            'cash_paid_to_employees': statement.cash_paid_to_employees,
            'cash_paid_for_taxes': statement.cash_paid_for_taxes,

            # 财务比率
            'roe': statement.roe,
            'roa': statement.roa,
            'roic': statement.roic,
            'gross_profit_margin': statement.gross_profit_margin,
            'operating_profit_margin': statement.operating_profit_margin,
            'net_profit_margin': statement.net_profit_margin,

            'current_ratio': statement.current_ratio,
            'quick_ratio': statement.quick_ratio,
            'debt_to_equity': statement.debt_to_equity,
            'debt_to_assets': statement.debt_to_assets,
            'asset_liability_ratio': statement.asset_liability_ratio,
            'interest_coverage': statement.interest_coverage,

            'asset_turnover': statement.asset_turnover,
            'inventory_turnover': statement.inventory_turnover,
            'receivables_turnover': statement.receivables_turnover,

            'revenue_growth': statement.revenue_growth,
            'profit_growth': statement.profit_growth,
            'asset_growth': statement.asset_growth,

            # 元数据
            'plugin_specific_data': statement.plugin_specific_data,
            'data_source': statement.data_source,
            'created_at': statement.created_at,
            'updated_at': statement.updated_at,
            'data_quality_score': statement.data_quality_score
        }

    @staticmethod
    def from_pandas(df: pd.DataFrame) -> List[FinancialStatement]:
        """
        从pandas DataFrame批量转换财务报表

        Args:
            df: 包含财务报表数据的DataFrame

        Returns:
            财务报表对象列表

        Raises:
            DataValidationError: 数据验证失败
        """
        return FinancialStatementConverter.from_dataframe(df)

    @staticmethod
    def from_dataframe(df: pd.DataFrame) -> List[FinancialStatement]:
        """
        从DataFrame批量创建财务报表对象

        Args:
            df: 财务数据DataFrame

        Returns:
            财务报表对象列表
        """
        if not isinstance(df, pd.DataFrame):
            raise DataValidationError(
                f"from_dataframe须DataFrame,拒绝{type(df).__name__}")
        if len(df) > _MAX_BATCH_ITEMS213:
            raise DataValidationError(
                f"from_dataframe超批量上限{_MAX_BATCH_ITEMS213}拒绝: {len(df)}")
        statements = []
        _errors = []
        _records = df.to_dict('records')
        for _i, row_dict in enumerate(_records):
            try:
                statements.append(FinancialStatementConverter.from_dict(row_dict))
            except Exception as e:
                _errors.append(f"第{_i+1}行: {e}")
                logger.error(f"转换财务报表数据失败: {e}, 数据: {row_dict}")
        if _errors:
            logger.warning(f"财务报表批量转换partial: 成功{len(statements)} 失败{len(_errors)}/{len(_records)}")
        return ConversionBatchResult(statements, errors=_errors, total=len(_records))

    @staticmethod
    def to_dataframe(statements: List[FinancialStatement]) -> pd.DataFrame:
        """
        转换为DataFrame

        Args:
            statements: 财务报表对象列表

        Returns:
            财务数据DataFrame
        """
        _items = _bounded_batch_items(statements, 'statements')
        if any(not hasattr(s, 'to_dict') for s in _items):
            raise DataValidationError("statements含无to_dict项拒绝")
        data = [statement.to_dict() for statement in _items]
        return pd.DataFrame(data)

    @staticmethod
    def validate_and_calculate_ratios(statement: FinancialStatement) -> FinancialStatement:
        """
        验证数据并计算财务比率

        Args:
            statement: 财务报表对象

        Returns:
            计算完比率的财务报表对象
        """
        # 数据验证
        if not isinstance(statement.symbol, str) or not statement.symbol.strip():
            raise DataValidationError("股票代码不能为空")

        if not statement.report_date:
            raise DataValidationError("报告日期不能为空")
        _rd = statement.report_date.date() if isinstance(statement.report_date, datetime) else statement.report_date
        from core.future_gate import moment_is_future as _mif221
        if isinstance(_rd, date) and _mif221(_rd, date_only=True):
            raise DataValidationError(f"未来报告期拒绝: {_rd}")

        # 计算财务比率
        return calculate_financial_ratios(statement)

class MacroEconomicDataConverter:
    """宏观经济数据转换器"""

    @staticmethod
    def from_dict(data: Dict[str, Any]) -> MacroEconomicData:
        """
        从字典创建宏观经济数据对象

        Args:
            data: 数据字典

        Returns:
            宏观经济数据对象

        Raises:
            DataValidationError: 数据验证失败
        """
        try:
            if not isinstance(data, dict):
                raise DataValidationError("宏观数据data须dict")
            data = _copy.deepcopy(data)
            _apply_aliases(data, {'source': 'data_source'})

            # 如果没有提供category，尝试从indicator_code推断
            if 'category' not in data or data['category'] is None:
                indicator_code = str(data.get('indicator_code') or '').upper()
                if 'GDP' in indicator_code:
                    data['category'] = 'GDP'
                elif 'CPI' in indicator_code:
                    data['category'] = 'CPI'
                elif 'PMI' in indicator_code:
                    data['category'] = 'PMI'
                elif 'RATE' in indicator_code or 'INTEREST' in indicator_code:
                    data['category'] = '利率'
                else:
                    data['category'] = '其他'  # 默认分类

            # 验证必需字段
            required_fields = ['indicator_code', 'indicator_name', 'data_date', 'frequency', 'value', 'unit', 'category']
            for field in required_fields:
                if field not in data or data[field] is None:
                    raise DataValidationError(f"缺少必需字段: {field}")

            # 处理日期字段
            for _f in ('data_date', 'release_date', 'next_release_date'):
                if isinstance(data.get(_f), datetime):
                    data[_f] = data[_f].date()
            date_fields = ['data_date', 'release_date', 'next_release_date']
            for field in date_fields:
                if field in data and isinstance(data[field], str):
                    try:
                        data[field] = datetime.fromisoformat(data[field]).date()
                    except ValueError:
                        try:
                            data[field] = datetime.strptime(data[field], '%Y-%m-%d').date()
                        except ValueError:
                            raise DataValidationError(f"日期字段 {field} 解析失败: {data[field]!r}")
            if not isinstance(data.get('data_date'), date):
                raise DataValidationError(f"data_date须日期: {data.get('data_date')!r}")
            from core.future_gate import moment_is_future as _mif221
            if _mif221(data['data_date'], date_only=True):
                raise DataValidationError(f"data_date为未来日期拒绝: {data['data_date']}")
            for _f in ('indicator_code', 'indicator_name', 'frequency', 'unit', 'category'):
                if not isinstance(data.get(_f), str) or not data[_f].strip():
                    raise DataValidationError(f"{_f}须非空字符串: {data.get(_f)!r}")

            # 处理Decimal字段
            decimal_fields = [
                'value', 'previous_value', 'forecast_value', 'historical_high',
                'historical_low', 'historical_average', 'mom_change', 'yoy_change',
                'qoq_change', 'data_quality_score'
            ]

            _convert_decimal_fields(data, decimal_fields)
            if data.get('value') is None:
                raise DataValidationError("value转换后为空拒绝")
            _convert_datetime_fields(data, ['created_at', 'updated_at'])
            _convert_plugin_data(data)

            # 处理布尔字段:strict,歧义值拒绝不猜
            from core.bool_parsing import strict_bool as _sb, is_valid_bool_value as _ivb
            for field in ('seasonally_adjusted', 'is_preliminary', 'is_revised'):
                if field in data and data[field] is not None:
                    if not _ivb(data[field]):
                        raise DataValidationError(f"布尔字段 {field} 非法: {data[field]!r}")
                    data[field] = _sb(data[field])

            from dataclasses import fields as _dc_fields
            _allowed = {f.name for f in _dc_fields(MacroEconomicData)}
            return MacroEconomicData(**{k: v for k, v in data.items() if k in _allowed})

        except Exception as e:
            raise DataValidationError(f"宏观经济数据转换失败: {e}")

    @staticmethod
    def to_dict(macro_data: MacroEconomicData) -> Dict[str, Any]:
        """
        转换为字典

        Args:
            macro_data: 宏观经济数据对象

        Returns:
            数据字典
        """
        return macro_data.to_dict()

    @staticmethod
    def to_duckdb_record(macro_data: MacroEconomicData) -> Dict[str, Any]:
        """
        转换为DuckDB插入记录

        Args:
            macro_data: 宏观经济数据对象

        Returns:
            DuckDB插入记录字典
        """
        return {
            'indicator_code': macro_data.indicator_code,
            'indicator_name': macro_data.indicator_name,
            'data_date': macro_data.data_date,
            'frequency': macro_data.frequency,

            'value': macro_data.value,
            'unit': macro_data.unit,
            'previous_value': macro_data.previous_value,
            'forecast_value': macro_data.forecast_value,

            'category': macro_data.category,
            'subcategory': macro_data.subcategory,
            'indicator_type': macro_data.indicator_type,

            'country': macro_data.country,
            'region': macro_data.region,
            'city': macro_data.city,

            'seasonally_adjusted': macro_data.seasonally_adjusted,
            'is_preliminary': macro_data.is_preliminary,
            'is_revised': macro_data.is_revised,
            'revision_count': macro_data.revision_count,

            'release_date': macro_data.release_date,
            'release_time': macro_data.release_time,
            'next_release_date': macro_data.next_release_date,

            'data_source': macro_data.data_source,
            'source_code': macro_data.source_code,
            'publisher': macro_data.publisher,

            'historical_high': macro_data.historical_high,
            'historical_low': macro_data.historical_low,
            'historical_average': macro_data.historical_average,

            'mom_change': macro_data.mom_change,
            'yoy_change': macro_data.yoy_change,
            'qoq_change': macro_data.qoq_change,

            'plugin_specific_data': macro_data.plugin_specific_data,
            'created_at': macro_data.created_at,
            'updated_at': macro_data.updated_at,
            'data_quality_score': macro_data.data_quality_score
        }

    @staticmethod
    def from_pandas(df: pd.DataFrame) -> List[MacroEconomicData]:
        """
        从pandas DataFrame批量转换宏观经济数据

        Args:
            df: 包含宏观经济数据的DataFrame

        Returns:
            宏观经济数据对象列表

        Raises:
            DataValidationError: 数据验证失败
        """
        return MacroEconomicDataConverter.from_dataframe(df)

    @staticmethod
    def from_dataframe(df: pd.DataFrame) -> List[MacroEconomicData]:
        """
        从DataFrame批量创建宏观经济数据对象

        Args:
            df: 宏观经济数据DataFrame

        Returns:
            宏观经济数据对象列表
        """
        if not isinstance(df, pd.DataFrame):
            raise DataValidationError(
                f"from_dataframe须DataFrame,拒绝{type(df).__name__}")
        if len(df) > _MAX_BATCH_ITEMS213:
            raise DataValidationError(
                f"from_dataframe超批量上限{_MAX_BATCH_ITEMS213}拒绝: {len(df)}")
        macro_data_list = []
        _errors = []
        _records = df.to_dict('records')
        for _i, row_dict in enumerate(_records):
            try:
                macro_data_list.append(MacroEconomicDataConverter.from_dict(row_dict))
            except Exception as e:
                _errors.append(f"第{_i+1}行: {e}")
                logger.error(f"转换宏观经济数据失败: {e}, 数据: {row_dict}")
        if _errors:
            logger.warning(f"宏观数据批量转换partial: 成功{len(macro_data_list)} 失败{len(_errors)}/{len(_records)}")
        return ConversionBatchResult(macro_data_list, errors=_errors, total=len(_records))

    @staticmethod
    def to_dataframe(macro_data_list: List[MacroEconomicData]) -> pd.DataFrame:
        """
        转换为DataFrame

        Args:
            macro_data_list: 宏观经济数据对象列表

        Returns:
            宏观经济数据DataFrame
        """
        _items = _bounded_batch_items(macro_data_list, 'macro_data_list')
        if any(not hasattr(s, 'to_dict') for s in _items):
            raise DataValidationError("macro_data_list含无to_dict项拒绝")
        data = [macro_data.to_dict() for macro_data in _items]
        return pd.DataFrame(data)

    @staticmethod
    def validate_and_calculate_changes(macro_data: MacroEconomicData,
                                       previous_period_value: Optional[Decimal] = None,
                                       same_period_last_year_value: Optional[Decimal] = None) -> MacroEconomicData:
        """
        验证数据并计算变化率

        Args:
            macro_data: 宏观经济数据对象
            previous_period_value: 上期值
            same_period_last_year_value: 去年同期值

        Returns:
            计算完变化率的宏观经济数据对象
        """
        # 数据验证
        if not macro_data.indicator_code:
            raise DataValidationError("指标代码不能为空")

        if not macro_data.indicator_name:
            raise DataValidationError("指标名称不能为空")

        if not macro_data.data_date:
            raise DataValidationError("数据日期不能为空")

        if macro_data.value is None:
            raise DataValidationError("指标值不能为空")

        # 计算变化率
        macro_data.calculate_changes(previous_period_value, same_period_last_year_value)

        return macro_data

class BatchDataConverter:
    """批量数据转换器"""

    @staticmethod
    def convert_financial_statements_batch(data_list: List[Dict[str, Any]],
                                           calculate_ratios: bool = True) -> List[FinancialStatement]:
        """
        批量转换财务报表数据

        Args:
            data_list: 数据字典列表
            calculate_ratios: 是否计算财务比率

        Returns:
            财务报表对象列表
        """
        data_list = _bounded_batch_items(data_list)
        statements = []
        errors = []

        for i, data in enumerate(data_list):
            try:
                statement = FinancialStatementConverter.from_dict(data)

                if calculate_ratios:
                    statement = FinancialStatementConverter.validate_and_calculate_ratios(statement)

                statements.append(statement)

            except Exception as e:
                error_msg = f"第 {i+1} 条财务数据转换失败: {e}"
                errors.append(error_msg)
                logger.error(error_msg)

        if errors:
            logger.warning(f"批量转换完成，成功: {len(statements)}, 失败: {len(errors)}")

        return ConversionBatchResult(statements, errors=errors, total=len(data_list))

    @staticmethod
    def convert_macro_economic_data_batch(data_list: List[Dict[str, Any]]) -> List[MacroEconomicData]:
        """
        批量转换宏观经济数据

        Args:
            data_list: 数据字典列表

        Returns:
            宏观经济数据对象列表
        """
        data_list = _bounded_batch_items(data_list)
        macro_data_list = []
        errors = []

        for i, data in enumerate(data_list):
            try:
                macro_data = MacroEconomicDataConverter.from_dict(data)
                macro_data_list.append(macro_data)

            except Exception as e:
                error_msg = f"第 {i+1} 条宏观经济数据转换失败: {e}"
                errors.append(error_msg)
                logger.error(error_msg)

        if errors:
            logger.warning(f"批量转换完成，成功: {len(macro_data_list)}, 失败: {len(errors)}")

        return ConversionBatchResult(macro_data_list, errors=errors, total=len(data_list))

    @staticmethod
    def prepare_for_duckdb_insert(data_objects: List[Union[FinancialStatement, MacroEconomicData]]) -> List[Tuple]:
        """
        准备DuckDB批量插入数据

        Args:
            data_objects: 数据对象列表

        Returns:
            DuckDB插入记录列表
        """
        data_objects = _bounded_batch_items(data_objects, 'data_objects')
        records = []
        _errors = []
        for _i, obj in enumerate(data_objects):
            try:
                if isinstance(obj, FinancialStatement):
                    record = FinancialStatementConverter.to_duckdb_record(obj)
                elif isinstance(obj, MacroEconomicData):
                    record = MacroEconomicDataConverter.to_duckdb_record(obj)
                else:
                    _errors.append(f"第{_i+1}条不支持的数据类型: {type(obj).__name__}")
                    logger.warning(f"不支持的数据类型: {type(obj)}")
                    continue
                records.append(record)
            except Exception as e:
                _errors.append(f"第{_i+1}条: {e}")
                logger.error(f"准备DuckDB插入记录失败: {e}")
        return ConversionBatchResult(records, errors=_errors, total=len(data_objects))
