#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Fundamental Data Manager
基本面数据管理器

负责财务报表、公司公告、分析师评级等基本面数据的获取、处理和标准化。
使用真实的数据源API，集成多个基本面数据提供商。

主要功能：
1. 财务报表数据获取和处理
2. 公司公告智能解析
3. 分析师评级数据管理
4. 数据质量验证和标准化
5. 多数据源聚合和去重

作者: FactorWeave-Quant Team
版本: 1.0.0
日期: 2024
"""

import asyncio
import requests
import json
from datetime import datetime, timedelta
from typing import List, Dict, Any, Optional, Union
import pandas as pd
from loguru import logger

from core.plugin_types import AssetType, DataType
from core.data_source_extensions import IDataSourcePlugin, PluginInfo, HealthCheckResult
from core.tet_data_pipeline import StandardQuery, StandardData
from core.data_standardization_engine import DataStandardizationEngine
from core.data_validator import DataValidator
from core.services.announcement_parser import AnnouncementParser

logger = logger.bind(module=__name__)

_IDENTITY_KEYS = ('symbol', 'code', 'stock_code', 'ts_code', 'ticker')

def _identity_ok(item, symbol) -> bool:
    """全身份键互核:无身份键拒绝(不贴请求身份冒充溯源),任一键空/冲突/
    两两不一致/与请求不一致拒绝。"""
    if not isinstance(item, dict) or not symbol:
        return False
    _present = [k for k in _IDENTITY_KEYS if k in item]
    if not _present:
        return False
    _vals = [item[k] for k in _present]
    if any(v is None or isinstance(v, bool)
           or str(v).strip().lower() in ('', 'nan', 'none', '<na>') for v in _vals):
        return False
    from core.symbol_identity import symbols_match
    if any(not symbols_match(str(v), str(symbol)) for v in _vals):
        return False
    return all(symbols_match(str(a), str(b))
               for i, a in enumerate(_vals) for b in _vals[i + 1:])

class FundamentalDataManager:
    """
    基本面数据管理器
    负责财务报表、公司公告、分析师评级等基本面数据的获取、处理和标准化。
    """

    def __init__(self, data_standardizer: DataStandardizationEngine, data_validator: DataValidator, announcement_parser: AnnouncementParser, uni_plugin_manager: 'UniPluginDataManager'):
        self.data_standardizer = data_standardizer
        self.data_validator = data_validator
        self.announcement_parser = announcement_parser
        self.uni_plugin_manager = uni_plugin_manager  # 通过TET框架调用插件
        self.fundamental_plugins: Dict[str, Any] = {}
        logger.info("FundamentalDataManager 初始化完成，集成TET框架。")

    async def register_fundamental_plugin(self, plugin_id: str, plugin: IDataSourcePlugin):
        """注册基本面数据源插件"""
        self.fundamental_plugins[plugin_id] = plugin
        logger.info(f"基本面数据源插件 '{plugin_id}' 已注册。")

    async def get_financial_statements(self, symbol: str, report_type: str, periods: int, asset_type: AssetType, source_plugin_id: Optional[str] = None, as_of=None) -> Optional[pd.DataFrame]:
        """
        获取财务报表数据
        通过TET框架统一调用插件API
        """
        # B11 PIT fail-closed: as_of=None 不再整表返回(静默未来函数);
        # 看最新须显式 as_of='latest', 回测传日期做 PIT 过滤。
        if as_of is None:
            raise ValueError("as_of 必填: 日期做PIT过滤, 或显式 'latest' 看最新")
        logger.info(f"通过TET框架获取财务报表: 股票={symbol}, 类型={report_type}, 周期={periods}, 插件={source_plugin_id}")

        try:
            # 通过TET框架构建查询
            from core.tet_data_pipeline import StandardQuery
            query = StandardQuery(
                symbol=symbol,
                data_type=DataType.FINANCIAL_STATEMENT,
                asset_type=asset_type,
                source_plugin_id=source_plugin_id,
                extra_params={
                    'report_type': report_type,
                    'periods': periods
                }
            )

            # 通过TET框架调用插件
            context = self.uni_plugin_manager.create_request_context(query)
            result = await self.uni_plugin_manager.execute_data_request(context)

            if result:
                # 处理返回的数据
                processed_data = await self._process_financial_data(result, context.actual_plugin_id, symbol, report_type)
                if processed_data is not None and not processed_data.empty:
                    if as_of == 'latest':
                        from datetime import date as _d
                        _today=_d.today().isoformat()
                        for _c in ('announcement_date','report_date'):
                            if _c in processed_data.columns:
                                processed_data=processed_data[processed_data[_c].astype(str).str[:10]<=_today]
                    if as_of != 'latest':
                        # R5 PIT: 历史回测只用 as_of 前已公告的报表
                        from core.quant_rules import pit_filter_records
                        kept = pit_filter_records(
                            processed_data.to_dict('records'), as_of)
                        processed_data = pd.DataFrame(kept)
                        logger.info(f"PIT过滤 as_of={as_of}: 保留 {len(processed_data)} 条")
                    logger.info(f"通过TET框架成功获取 {len(processed_data)} 条财务数据")
                    return processed_data
                else:
                    logger.warning(f"TET框架返回的财务数据处理失败: {symbol}")
            else:
                logger.warning(f"TET框架未返回财务报表数据: {symbol}")

        except Exception as e:
            logger.error(f"通过TET框架获取财务报表失败: {e}")
            import traceback
            logger.debug(f"详细错误信息: {traceback.format_exc()}")

        return None

    @staticmethod
    def _standardize_fundamental(item, data_type, plugin_id):
        """N2 基本面标准化(此前调不存在的方法恒返回None):
        dict 透传+字段归一, 保留公告日/报告期/来源, 数值字符串转 float。"""
        if not isinstance(item, dict):
            raise TypeError(f"基本面数据项须为dict: {type(item)}")
        import copy as _cp; out = _cp.deepcopy(item)
        out.setdefault('source', plugin_id)
        for src, dst in (('REPORT_DATE', 'report_date'), ('NOTICE_DATE', 'announcement_date'),
                         ('notice_date', 'announcement_date'), ('公告日期', 'announcement_date')):
            if out.get(src) and not out.get(dst):
                out[dst] = str(out[src])[:10]
        _keep={'symbol','code','report_date','announcement_date','source','report_type','name','period','date','REPORT_DATE','NOTICE_DATE'}
        for k, v in list(out.items()):
            if isinstance(v, str) and k not in _keep:
                try:
                    import math as _m; _fv=float(v.replace(',', ''))
                    if _m.isfinite(_fv): out[k]=_fv
                except (ValueError, AttributeError):
                    pass
        return out

    @staticmethod
    def _validate_fundamental(item, data_type) -> bool:
        """验证须在覆写 symbol 前调用:身份键齐全互核、至少一个真实数据字段、
        数值有限非bool、日期可解析且不未来。仅有身份的空壳不通过。"""
        if not isinstance(item, dict) or not item:
            return False
        _ids = [item[k] for k in _IDENTITY_KEYS if k in item]
        if not _ids or any(v is None or isinstance(v, bool)
                           or str(v).strip().lower() in ('', 'nan', 'none', '<na>')
                           for v in _ids):
            return False
        from core.symbol_identity import symbols_match
        if any(not symbols_match(str(a), str(b))
               for i, a in enumerate(_ids) for b in _ids[i + 1:]):
            return False
        _meta = set(_IDENTITY_KEYS) | {'source', 'report_type', 'data_type'}
        _data = {k: v for k, v in item.items()
                 if k not in _meta and v is not None and str(v).strip() != ''}
        if not _data:
            return False
        import math
        from datetime import date as _date
        _flag_keys = {'degraded', 'partial', 'success', 'ok', 'is_mock',
                      'pit_known', 'stale', 'complete', 'available'}
        _date_keys = {'report_date', 'announcement_date', 'notice_date',
                      'publish_date', 'rating_date', 'date', 'REPORT_DATE',
                      'NOTICE_DATE', 'announce_date', 'end_date'}
        for _k, _v in item.items():
            if isinstance(_v, bool) and _k not in _flag_keys:
                return False
            if isinstance(_v, (int, float)) and not isinstance(_v, bool) \
                    and not math.isfinite(float(_v)):
                return False
            if isinstance(_v, str) and _v.strip().lower() in ('nan', 'inf', '-inf', '+inf', 'infinity'):
                return False
            if _k in _date_keys and _v is not None and str(_v).strip():
                try:
                    _d = _date.fromisoformat(str(_v).strip()[:10])
                except ValueError:
                    return False
                if _d > _date.today():
                    return False
        return True

    async def _process_financial_data(self, raw_data: Union[Dict, List[Dict]], plugin_id: str, symbol: str, report_type: str) -> Optional[pd.DataFrame]:
        """处理财务数据"""
        try:
            # 统一数据格式
            if isinstance(raw_data, dict):
                data_list = [raw_data]
            elif isinstance(raw_data, list):
                data_list = raw_data
            else:
                logger.error(f"不支持的财务数据格式: {type(raw_data)}")
                return None

            self.last_fundamental_degraded = False
            # 数据标准化和验证
            standard_data_list = []
            for item in data_list:
                try:
                    # 逐行身份校验:插件返回错symbol不改写成请求身份冒充溯源
                    import copy as _cp2; item=_cp2.deepcopy(item)
                    if not _identity_ok(item, symbol):
                        self.last_identity_dropped = getattr(self, 'last_identity_dropped', 0) + 1
                        self.last_fundamental_degraded = True
                        logger.warning(f"财务数据身份列冲突/不符/无身份丢弃: "
                                       f"{ {k: item.get(k) for k in _IDENTITY_KEYS if isinstance(item,dict) and k in item} } != {symbol}")
                        continue
                    # R4 PIT: 公告日映射, 无源字段不编造 (pit_fundamental_ok fail-closed)
                    if not item.get('announcement_date'):
                        for _k in ('NOTICE_DATE','notice_date','公告日期','announce_date'):
                            if item.get(_k):
                                item['announcement_date'] = str(item[_k])[:10]; break
                    # 标准化+验证都在覆写 symbol 前:无身份/坏数值/未来日期不得被贴标洗白
                    standard_item = self._standardize_fundamental(item, DataType.FINANCIAL_STATEMENT, plugin_id)
                    if self._validate_fundamental(standard_item, DataType.FINANCIAL_STATEMENT):
                        standard_item['symbol'] = symbol
                        standard_item['report_type'] = report_type
                        standard_item.setdefault('source', plugin_id)
                        standard_data_list.append(standard_item)
                    else:
                        self.last_fundamental_degraded = True
                        logger.warning(f"财务数据项验证失败，跳过: {item.get('period', 'unknown')}")

                except Exception as e:
                    logger.warning(f"处理财务数据项失败: {e}")
                    continue

            if standard_data_list:
                df = pd.DataFrame(standard_data_list)
                if getattr(self, 'last_fundamental_degraded', False):
                    df.attrs['degraded'] = True
                # 按报告期排序
                if 'report_date' in df.columns:
                    df = df.sort_values('report_date', ascending=False)
                return df
            else:
                logger.warning(f"所有财务数据项都验证失败")
                return None

        except Exception as e:
            logger.error(f"处理财务数据失败: {e}")
            return None

    async def get_company_announcements(self, symbol: str, announcement_type: Optional[str] = None, start_date: Optional[datetime] = None, end_date: Optional[datetime] = None, source_plugin_id: Optional[str] = None) -> List[Dict]:
        """
        获取公司公告
        使用真实的API调用获取公告数据
        """
        logger.info(f"获取公司公告: 股票={symbol}, 类型={announcement_type}, 插件={source_plugin_id}")

        all_announcements = []
        _anno_errors = []

        for plugin_id, plugin in self.fundamental_plugins.items():
            if source_plugin_id and plugin_id != source_plugin_id:
                continue

            try:
                # 检查插件能力
                plugin_info = plugin.get_plugin_info()
                if DataType.ANNOUNCEMENT not in plugin_info.capabilities.get('data_types', []):
                    logger.debug(f"插件 {plugin_id} 不支持公告数据")
                    continue

                # 调用插件API获取公告
                raw_announcements = None
                if hasattr(plugin, 'get_company_announcements'):
                    raw_announcements = await plugin.get_company_announcements(symbol, announcement_type, start_date, end_date)
                elif hasattr(plugin, 'get_announcements'):
                    raw_announcements = await plugin.get_announcements(symbol, announcement_type, start_date, end_date)
                elif hasattr(plugin, 'fetch_company_news'):
                    raw_announcements = await plugin.fetch_company_news(symbol, start_date, end_date)
                else:
                    logger.warning(f"插件 {plugin_id} 不支持公告获取")
                    continue

                if raw_announcements:
                    processed_announcements = await self._process_announcement_data(raw_announcements, plugin_id, symbol)
                    all_announcements.extend(processed_announcements)
                    logger.info(f"从插件 {plugin_id} 获取到 {len(processed_announcements)} 条公告")

            except Exception as e:
                _anno_errors.append(f"{plugin_id}: {e}")
                logger.error(f"从插件 {plugin_id} 获取公司公告失败: {e}")

        # 去重和排序
        self.last_announcement_error = '; '.join(_anno_errors) or None
        unique_announcements = self._deduplicate_announcements(all_announcements)
        logger.info(f"获取公司公告完成，共 {len(unique_announcements)} 条（去重后）")

        return unique_announcements

    async def _process_announcement_data(self, raw_announcements: List[Dict], plugin_id: str, symbol: str) -> List[Dict]:
        """处理公告数据"""
        processed_announcements = []
        self.last_fundamental_degraded = False

        for raw_anno in raw_announcements:
            try:
                import copy as _cp3; raw_anno=_cp3.deepcopy(raw_anno)  # 迭代129: 不改写插件缓存活引用
                if not _identity_ok(raw_anno, symbol):
                    self.last_identity_dropped = getattr(self, 'last_identity_dropped', 0) + 1
                    self.last_fundamental_degraded = True
                    logger.warning(f"公告身份列冲突/不符/无身份丢弃: "
                                   f"{ {k: raw_anno.get(k) for k in _IDENTITY_KEYS if isinstance(raw_anno,dict) and k in raw_anno} } != {symbol}"); continue
                standard_anno = self._standardize_fundamental(raw_anno, DataType.ANNOUNCEMENT, plugin_id)
                if self._validate_fundamental(standard_anno, DataType.ANNOUNCEMENT):
                    standard_anno['symbol'] = symbol
                    standard_anno['source'] = plugin_id
                    # 使用公告解析引擎进行智能解析
                    from dataclasses import asdict, is_dataclass
                    _parsed = self.announcement_parser.parse_announcement(
                        str(standard_anno.get('title', '')),
                        str(standard_anno.get('content', '')))
                    _extra = asdict(_parsed) if is_dataclass(_parsed) else {}
                    processed_announcements.append({**standard_anno, **_extra})
                else:
                    logger.warning(f"公告数据验证失败，跳过: {raw_anno.get('title', 'unknown')}")

            except Exception as e:
                logger.warning(f"处理公告数据失败: {e}")
                continue

        return processed_announcements

    def _deduplicate_announcements(self, announcements: List[Dict]) -> List[Dict]:
        """公告去重"""
        seen_titles = set()
        unique_announcements = []

        # 按发布时间排序
        sorted_announcements = sorted(announcements, key=lambda x: x.get('publish_date', ''), reverse=True)

        for announcement in sorted_announcements:
            title = announcement.get('title', '')
            # 简单的标题去重
            if title and title not in seen_titles:
                seen_titles.add(title)
                unique_announcements.append(announcement)

        return unique_announcements

    async def get_analyst_ratings(self, symbol: str, start_date: Optional[datetime] = None, end_date: Optional[datetime] = None, source_plugin_id: Optional[str] = None) -> Optional[pd.DataFrame]:
        """
        获取分析师评级数据
        使用真实的API调用获取评级数据
        """
        logger.info(f"获取分析师评级: 股票={symbol}, 插件={source_plugin_id}")

        all_ratings = []
        _rating_errors = []

        for plugin_id, plugin in self.fundamental_plugins.items():
            if source_plugin_id and plugin_id != source_plugin_id:
                continue

            try:
                # 检查插件能力
                plugin_info = plugin.get_plugin_info()
                if DataType.ANALYST_RATING not in plugin_info.capabilities.get('data_types', []):
                    logger.debug(f"插件 {plugin_id} 不支持分析师评级数据")
                    continue

                # 调用插件API获取评级
                raw_ratings = None
                if hasattr(plugin, 'get_analyst_ratings'):
                    raw_ratings = await plugin.get_analyst_ratings(symbol, start_date, end_date)
                elif hasattr(plugin, 'get_research_reports'):
                    raw_ratings = await plugin.get_research_reports(symbol, start_date, end_date)
                elif hasattr(plugin, 'fetch_analyst_data'):
                    raw_ratings = await plugin.fetch_analyst_data(symbol, start_date, end_date)
                else:
                    logger.warning(f"插件 {plugin_id} 不支持分析师评级获取")
                    continue

                if raw_ratings:
                    processed_ratings = await self._process_rating_data(raw_ratings, plugin_id, symbol)
                    all_ratings.extend(processed_ratings)
                    logger.info(f"从插件 {plugin_id} 获取到 {len(processed_ratings)} 条评级")

            except Exception as e:
                _rating_errors.append(f"{plugin_id}: {e}")
                logger.error(f"从插件 {plugin_id} 获取分析师评级失败: {e}")

        self.last_rating_error = '; '.join(_rating_errors) or None
        if all_ratings:
            df = pd.DataFrame(all_ratings)
            # 按评级日期排序
            if 'rating_date' in df.columns:
                df = df.sort_values('rating_date', ascending=False)
            logger.info(f"获取分析师评级完成，共 {len(df)} 条")
            return df
        else:
            logger.warning(f"未获取到 {symbol} 的分析师评级数据")
            return None

    async def _process_rating_data(self, raw_ratings: Union[Dict, List[Dict]], plugin_id: str, symbol: str) -> List[Dict]:
        """处理评级数据"""
        processed_ratings = []

        # 统一数据格式
        if isinstance(raw_ratings, dict):
            ratings_list = [raw_ratings]
        else:
            ratings_list = raw_ratings

        for raw_rating in ratings_list:
            try:
                import copy as _cp4; raw_rating=_cp4.deepcopy(raw_rating)  # 迭代129: 不改写插件缓存活引用
                if not _identity_ok(raw_rating, symbol):
                    self.last_identity_dropped = getattr(self, 'last_identity_dropped', 0) + 1
                    self.last_fundamental_degraded = True
                    logger.warning(f"评级身份列冲突/不符/无身份丢弃: "
                                   f"{ {k: raw_rating.get(k) for k in _IDENTITY_KEYS if isinstance(raw_rating,dict) and k in raw_rating} } != {symbol}"); continue
                standard_rating = self._standardize_fundamental(raw_rating, DataType.ANALYST_RATING, plugin_id)
                if self._validate_fundamental(standard_rating, DataType.ANALYST_RATING):
                    standard_rating['symbol'] = symbol
                    standard_rating['source'] = plugin_id
                    processed_ratings.append(standard_rating)
                else:
                    logger.warning(f"分析师评级数据验证失败，跳过: {raw_rating.get('institution', 'unknown')}")

            except Exception as e:
                logger.warning(f"处理分析师评级数据失败: {e}")
                continue

        return processed_ratings

    async def get_comprehensive_fundamental_data(self, symbol: str, asset_type: AssetType, as_of='latest') -> Dict[str, Any]:
        """
        获取综合基本面数据
        包括财务报表、公告和分析师评级的综合信息
        """
        logger.info(f"获取综合基本面数据: {symbol}")

        comprehensive_data = {
            'symbol': symbol,
            'asset_type': asset_type.value,
            'update_time': datetime.now().isoformat(),  # 兼容旧键,语义=取数时刻非数据新鲜度
            'fetched_at': datetime.now().isoformat(),
            'financial_statements': {},
            'announcements': [],
            'analyst_ratings': None,
            'summary': {}
        }

        try:
            # 获取财务报表（最近4个季度）
            financial_tasks = []
            for report_type in ['income_statement', 'balance_sheet', 'cash_flow']:
                task = self.get_financial_statements(symbol, report_type, 4, asset_type, as_of=as_of)
                financial_tasks.append((report_type, task))

            # 并行获取财务数据
            for report_type, task in financial_tasks:
                try:
                    financial_data = await task
                    if financial_data is not None and not financial_data.empty:
                        comprehensive_data['financial_statements'][report_type] = financial_data.to_dict('records')
                except Exception as e:
                    logger.warning(f"获取 {report_type} 失败: {e}")

            end_date = datetime.now() if as_of=='latest' else (as_of if isinstance(as_of,datetime) else datetime.fromisoformat(str(as_of)[:10]))
            start_date = end_date - timedelta(days=90)
            announcements = await self.get_company_announcements(symbol, start_date=start_date, end_date=end_date)
            comprehensive_data['announcements'] = [a for a in announcements if str(a.get('publish_date') or a.get('date') or a.get('announcement_date') or '')[:10] <= end_date.date().isoformat()][:20]

            # 获取最近6个月的分析师评级
            start_date = end_date - timedelta(days=180)
            ratings = await self.get_analyst_ratings(symbol, start_date=start_date, end_date=end_date)
            if ratings is not None and not ratings.empty:
                comprehensive_data['analyst_ratings'] = ratings.to_dict('records')

            _missing = [k for k in ('income_statement','balance_sheet','cash_flow')
                        if k not in comprehensive_data['financial_statements']]
            # 报告期陈旧入degraded:报表多年旧不因刚取数就新鲜(容忍约2季+披露滞后,待主人定)
            _report_dates = []
            for _recs in comprehensive_data['financial_statements'].values():
                for _r in _recs:
                    for _k in ('report_date', 'end_date', 'date', 'REPORT_DATE'):
                        if _r.get(_k):
                            _report_dates.append(str(_r[_k])[:10]); break
            _latest_report = max(_report_dates) if _report_dates else None
            comprehensive_data['latest_report_date'] = _latest_report
            _report_stale = True
            if _latest_report:
                try:
                    _age = (datetime.now() - datetime.fromisoformat(_latest_report)).days
                    _report_stale = not (-1 <= _age <= 270)
                except Exception:
                    _report_stale = True
            comprehensive_data['report_stale'] = _report_stale
            comprehensive_data['degraded'] = bool(
                getattr(self, 'last_fundamental_degraded', False)
                or _missing or not announcements or _report_stale
                or comprehensive_data['analyst_ratings'] is None)
            comprehensive_data['missing_sections'] = _missing
            # 生成摘要
            comprehensive_data['summary'] = self._generate_fundamental_summary(comprehensive_data)

            logger.info(f"综合基本面数据获取完成: {symbol}")
            return comprehensive_data

        except Exception as e:
            logger.error(f"获取综合基本面数据失败: {e}")
            comprehensive_data['error'] = str(e)
            return comprehensive_data

    def _generate_fundamental_summary(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """生成基本面数据摘要"""
        summary = {
            'financial_health': 'unknown',
            'recent_announcements_count': len(data.get('announcements', [])),
            'analyst_consensus': 'unknown',
            'data_completeness': 0.0
        }

        try:
            # 计算数据完整性
            completeness_score = 0
            if data.get('financial_statements'):
                completeness_score += 0.4
            if data.get('announcements'):
                completeness_score += 0.3
            if data.get('analyst_ratings'):
                completeness_score += 0.3

            summary['data_completeness'] = completeness_score

            # 分析师共识
            ratings = data.get('analyst_ratings')
            if ratings:
                rating_values = [r.get('rating_numeric', 0) for r in ratings if r.get('rating_numeric')]
                if rating_values:
                    avg_rating = sum(rating_values) / len(rating_values)
                    if avg_rating >= 4:
                        summary['analyst_consensus'] = 'strong_buy'
                    elif avg_rating >= 3:
                        summary['analyst_consensus'] = 'buy'
                    elif avg_rating >= 2:
                        summary['analyst_consensus'] = 'hold'
                    else:
                        summary['analyst_consensus'] = 'sell'

            # 财务健康度（简化评估）
            financial_statements = data.get('financial_statements', {})
            # 无真实健康度模型:有报表不等于stable,保持unknown不编造

        except Exception as e:
            logger.warning(f"生成基本面摘要失败: {e}")

        return summary
