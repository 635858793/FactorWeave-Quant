"""
数据质量监控Tab真实数据处理模块

提供真实的数据质量评估、数据源状态、异常检测等功能
用于替代Mock数据

作者: FactorWeave-Quant团队
版本: 1.0
"""

from typing import Dict, List, Any, Optional
from datetime import datetime, timedelta
import time
from loguru import logger
from core.cache_freshness import is_fresh_dt

# 延迟导入pandas，避免在模块级别导入时调用matplotlib.get_backend()
pd = None

def _import_pandas():
    """延迟导入pandas"""
    global pd
    if pd is None:
        import pandas as pd
    return pd


class RealDataQualityProvider:
    """真实数据质量数据提供者"""

    def __init__(self):
        """初始化"""
        self.quality_monitor = None
        self.data_manager = None
        self.plugin_manager = None  # 缓存PluginManager实例
        self._sources_cache = None  # 缓存数据源信息
        self._cache_time = None     # 缓存时间
        self._cache_ttl = 30        # 缓存有效期30秒
        self._services_initialized = False  # 延迟初始化标记

    def _ensure_services_initialized(self):
        """确保服务已初始化（延迟初始化）"""
        if self._services_initialized:
            return
        self._init_services()
        # 全部就绪才置位,部分失败可重试不永久降级
        self._services_initialized = bool(
            self.plugin_manager and self.quality_monitor and self.data_manager)

    def _init_services(self):
        """初始化服务"""
        try:
            from core.plugin_manager import PluginManager

            # 获取插件管理器（单例） - 优先初始化
            try:
                self.plugin_manager = PluginManager()
                logger.info("插件管理器已初始化（单例复用）")
            except Exception as e:
                logger.warning(f"插件管理器初始化失败: {e}")
                self.plugin_manager = None

            # 获取或创建质量监控器
            try:
                from core.containers import get_service_container
                from core.risk.data_quality_monitor import DataQualityMonitor

                container = get_service_container()  # 使用全局单例

                # 尝试从容器获取
                try:
                    self.quality_monitor = container.get('DataQualityMonitor')
                except Exception:
                    self.quality_monitor = None

                # 如果容器中没有，创建新实例
                if not self.quality_monitor:
                    try:
                        self.quality_monitor = DataQualityMonitor()
                        logger.info("创建新的DataQualityMonitor实例")
                    except Exception as create_error:
                        logger.warning(f"创建DataQualityMonitor失败: {create_error}")
                        self.quality_monitor = None

            except Exception as e:
                logger.warning(f"质量监控器初始化失败: {e}")
                self.quality_monitor = None

            # 获取数据管理器
            try:
                from core.containers import get_service_container
                from core.services.unified_data_manager import UnifiedDataManager

                container = get_service_container()  # 使用全局单例
                self.data_manager = container.get('UnifiedDataManager')
                if not self.data_manager:
                    self.data_manager = UnifiedDataManager()
                    logger.info("创建新的UnifiedDataManager实例")
            except Exception as e:
                logger.warning(f"数据管理器初始化失败: {e}")
                self.data_manager = None

        except Exception as e:
            logger.error(f"初始化服务失败: {e}")
            import traceback
            logger.error(f"详细错误: {traceback.format_exc()}")

    def get_quality_metrics(self) -> Dict[str, float]:
        """获取真实质量指标"""
        self._ensure_services_initialized()
        try:
            if not self.data_manager:
                self.last_quality_error = 'data_manager_unavailable'
                return self._get_default_metrics()

            # 从数据管理器获取统计信息
            all_stats = self.data_manager.get_statistics()

            # 提取数据质量统计（扁平化处理）
            # 合并所有相关字段到一个字典中，方便计算方法使用
            stats = {}
            if 'data_quality' in all_stats:
                stats.update(all_stats['data_quality'])
            if 'requests' in all_stats:
                stats.update(all_stats['requests'])
            if 'summary' in all_stats:
                stats.update(all_stats['summary'])

            # 计算质量指标
            metrics = {
                'completeness': self._calculate_completeness(stats),
                'accuracy': self._calculate_accuracy(stats),
                'timeliness': self._calculate_timeliness(stats),
                'consistency': self._calculate_consistency(stats),
                'validity': self._calculate_validity(stats),
                'uniqueness': self._calculate_uniqueness(stats)
            }

            self.last_quality_error = None
            return metrics

        except Exception as e:
            logger.error(f"获取质量指标失败: {e}")
            self.last_quality_error = str(e)
            import traceback
            logger.error(traceback.format_exc())
            return self._get_default_metrics()

    def _calculate_completeness(self, stats: Dict) -> float:
        """计算完整性"""
        try:
            total_expected = stats.get('expected_records')
            total_actual = stats.get('actual_records')
            if total_expected is None or total_actual is None:
                return None
            
            # 如果没有数据，返回默认值
            if total_expected == 0 and total_actual == 0:
                logger.debug("完整性计算：无数据，返回默认值0.95")
                return None  # unknown, not a fabricated high score
            
            # 如果预期记录数为0，避免除零错误
            if total_expected == 0:
                return None  # unknown, not a fabricated high score
            
            import math as _m
            if (isinstance(total_actual, bool) or isinstance(total_expected, bool)
                    or not isinstance(total_actual, (int, float))
                    or not isinstance(total_expected, (int, float))
                    or not (_m.isfinite(total_actual) and _m.isfinite(total_expected))
                    or total_actual < 0 or total_actual > total_expected):
                return None  # NaN不得钳成满分,未知显未知
            return min(1.0, total_actual / total_expected)
        except Exception as e:
            logger.warning(f"完整性计算失败: {e}，返回默认值0.95")
            return None  # unknown, not a fabricated high score

    @staticmethod
    def _ratio_score(bad, total):
        # 缺字段/负数/超总数/bool:未知None,不默认0错误满分不越界
        import math as _math
        if bad is None or total is None: return None
        if isinstance(bad, bool) or isinstance(total, bool): return None
        try: bad, total = float(bad), float(total)
        except (TypeError, ValueError): return None
        if not (_math.isfinite(bad) and _math.isfinite(total)) or total <= 0 or bad < 0 or bad > total:
            return None
        return max(0.0, min(1.0, 1.0 - bad / total))

    def _calculate_accuracy(self, stats: Dict) -> float:
        """计算准确性"""
        try:
            error_count = stats.get('error_count')
            total_count = stats.get('total_count')
            if not total_count:
                return None
            
            # 如果没有数据，返回默认值
            if total_count == 0:
                logger.debug("准确性计算：无数据，返回默认值0.97")
                return None  # unknown, not a fabricated high score
            
            return self._ratio_score(error_count, total_count)
        except Exception as e:
            logger.warning(f"准确性计算失败: {e}，返回默认值0.97")
            return None  # unknown, not a fabricated high score

    def _calculate_timeliness(self, stats: Dict) -> float:
        """计算时效性"""
        try:
            last_update = stats.get('last_update_time')
            if last_update:
                delay_seconds = (datetime.now() - last_update).total_seconds()
                if delay_seconds < -60:
                    return None  # 未来时间戳未知,不满分
                if delay_seconds <= 60:
                    return 1.0
                elif delay_seconds <= 300:
                    return 1.0 - (delay_seconds - 60) / 240 * 0.2
                else:
                    # 陈旧衰减到0(1小时),不保底0.80冒充新鲜
                    return max(0.0, 0.80 * (1 - (delay_seconds - 300) / 3300))
            return None  # no last_update_time: unknown
        except Exception:
            return None

    def _calculate_consistency(self, stats: Dict) -> float:
        """计算一致性"""
        try:
            inconsistent_count = stats.get('inconsistent_records')
            total_count = stats.get('total_count')
            if not total_count:
                return None
            
            # 如果没有数据，返回默认值
            if total_count == 0:
                logger.debug("一致性计算：无数据，返回默认值0.92")
                return None  # unknown, not a fabricated high score
            
            return self._ratio_score(inconsistent_count, total_count)
        except Exception as e:
            logger.warning(f"一致性计算失败: {e}，返回默认值0.92")
            return None  # unknown, not a fabricated high score

    def _calculate_validity(self, stats: Dict) -> float:
        """计算有效性"""
        try:
            invalid_count = stats.get('invalid_records')
            total_count = stats.get('total_count')
            if not total_count:
                return None
            
            # 如果没有数据，返回默认值
            if total_count == 0:
                logger.debug("有效性计算：无数据，返回默认值0.94")
                return None  # unknown, not a fabricated high score
            
            return self._ratio_score(invalid_count, total_count)
        except Exception as e:
            logger.warning(f"有效性计算失败: {e}，返回默认值0.94")
            return None  # unknown, not a fabricated high score

    def _calculate_uniqueness(self, stats: Dict) -> float:
        """计算唯一性"""
        try:
            duplicate_count = stats.get('duplicate_records')
            total_count = stats.get('total_count')
            if not total_count:
                return None
            
            # 如果没有数据，返回默认值
            if total_count == 0:
                logger.debug("唯一性计算：无数据，返回默认值0.96")
                return None  # unknown, not a fabricated high score
            
            return self._ratio_score(duplicate_count, total_count)
        except Exception as e:
            logger.warning(f"唯一性计算失败: {e}，返回默认值0.96")
            return None  # unknown, not a fabricated high score

    def _get_default_metrics(self) -> Dict[str, float]:
        """服务不可用时指标为未知(None)，不编造高分冒充健康。"""
        return {k: None for k in ('completeness', 'accuracy',
                'timeliness', 'consistency', 'validity', 'uniqueness')}

    def get_data_sources_quality(self) -> List[Dict[str, Any]]:
        """获取数据源质量信息（带缓存）"""
        self._ensure_services_initialized()
        try:
            from datetime import datetime, timedelta
            from core.plugin_manager import PluginStatus

            # 检查缓存是否有效
            if self._sources_cache and self._cache_time:
                if is_fresh_dt(self._cache_time, self._cache_ttl):
                    return __import__('copy').deepcopy(self._sources_cache)

            # 使用已初始化的插件管理器（避免重复加载）
            if not self.plugin_manager:
                logger.warning("插件管理器未初始化，跳过数据源质量获取")
                self.last_sources_error = 'plugin_manager_unavailable'
                return self._get_default_sources()

            plugins = self.plugin_manager.get_all_plugins()

            sources_data = []
            for plugin_name, plugin_info in plugins.items():
                # 检查插件状态 - plugin_info是dataclass，使用属性访问
                # 启用≠连接:无探针证据连接状态未知
                is_connected = None

                # No per-source quality measurement is wired up:
                # score stays None (未接入). The old hash(plugin_name)
                # score fabricated 0.90-0.99 health from the name.
                score = None
                completeness = None
                accuracy = None
                timeliness = None

                source_data = {
                    "name": plugin_name,
                    "connected": is_connected,
                    "score": score,
                    "completeness": completeness,
                    "accuracy": accuracy,
                    "timeliness": timeliness,
                    "last_update": None
                }
                sources_data.append(source_data)

            if not sources_data:
                self.last_sources_error = 'no_plugins'
                return self._get_default_sources()
            self.last_sources_error = None
            # 更新缓存(空结果不入正缓存)
            self._sources_cache = sources_data
            self._cache_time = datetime.now()
            return __import__('copy').deepcopy(sources_data)

        except Exception as e:
            logger.error(f"获取数据源质量失败: {e}")
            self.last_sources_error = str(e)
            return self._get_default_sources()

    def _get_default_sources(self) -> List[Dict[str, Any]]:
        """无数据源信息时返回空，不编造 System 健康源。"""
        return []

    def get_datatypes_quality(self) -> List[Dict[str, Any]]:
        """获取数据类型质量统计"""
        self._ensure_services_initialized()
        try:
            if not self.data_manager:
                self.last_datatypes_error = 'data_manager_unavailable'
                return self._get_default_datatypes()

            # 从数据库获取实际统计
            datatypes_data = []

            # K线数据统计
            try:
                kline_count = self._count_records('kline')
                kline_quality = self._assess_datatype_quality('kline', kline_count)
                datatypes_data.append({
                    "type": "KLINE",
                    "count": kline_count,
                    **kline_quality
                })
            except Exception as e:
                logger.warning(f"K线统计失败: {e}")

            # 股票列表统计 - 优化：添加缓存机制减少重复查询
            try:
                # 检查缓存
                current_time = time.time()
                if (hasattr(self, '_stock_list_cache') and
                    hasattr(self, '_stock_list_timestamp') and
                        __import__('core.cache_freshness', fromlist=['is_fresh_ts']).is_fresh_ts(self._stock_list_timestamp, 60, now=current_time)):
                    stock_list = self._stock_list_cache
                    logger.debug("使用缓存的股票列表数据")
                else:
                    stock_list = self.data_manager.get_asset_list('stock_a')
                    if stock_list is not None and hasattr(stock_list, 'empty') and not stock_list.empty:
                        self._stock_list_cache = stock_list
                        self._stock_list_timestamp = current_time
                    logger.debug("更新股票列表缓存")
                if stock_list is None or not hasattr(stock_list, 'empty'):
                    raise TypeError('stock_list非DataFrame')
                stock_count = len(stock_list) if not stock_list.empty else 0
                stock_quality = self._assess_datatype_quality('stock', stock_count)
                datatypes_data.append({
                    "type": "STOCK_LIST",
                    "count": stock_count,
                    **stock_quality
                })
            except Exception as e:
                logger.warning(f"股票列表统计失败: {e}")

            if not datatypes_data:
                self.last_datatypes_error = 'no_datatype_stats'
                return self._get_default_datatypes()
            self.last_datatypes_error = None
            return datatypes_data

        except Exception as e:
            logger.error(f"获取数据类型质量失败: {e}")
            self.last_datatypes_error = str(e)
            return self._get_default_datatypes()

    def _count_records(self, datatype: str):
        """记录数未接入真实查询时返回 None（未知），不返回占位数字。"""
        return None

    def _assess_datatype_quality(self, datatype: str, count) -> Dict[str, Any]:
        """未接入真实质量评估：分数/异常率未知(None)，不按记录数编造。"""
        return {"score": None, "anomalies": None,
                "missing_rate": None, "error_rate": None}

    def _get_default_datatypes(self) -> List[Dict[str, Any]]:
        """无统计时返回空，不编造记录数/分数。"""
        return []

    def get_anomaly_stats(self) -> Dict[str, int]:
        """获取异常统计"""
        self._ensure_services_initialized()
        try:
            if not self.quality_monitor:
                self.last_anomaly_error = 'quality_monitor_unavailable'
                return self._get_default_anomaly_stats()

            # 从质量监控器获取统计
            stats = self.quality_monitor.quality_stats

            _c = stats.get('critical_count'); _p = stats.get('poor_count'); _f = stats.get('fair_count')
            self.last_anomaly_error = None
            return {
                'today_anomalies': None,  # 累计计数无时间窗,不冒充今日
                'week_anomalies': None,
                'month_anomalies': None,
                'critical_anomalies': _c,
                'warning_anomalies': _p,
                'normal_anomalies': _f
            }

        except Exception as e:
            logger.error(f"获取异常统计失败: {e}")
            self.last_anomaly_error = str(e)
            return self._get_default_anomaly_stats()

    def _get_default_anomaly_stats(self) -> Dict[str, int]:
        """监控未接入时异常统计未知(空)，不编造数量。"""
        return {}

    def get_anomaly_records(self) -> List[Dict[str, Any]]:
        """获取异常记录"""
        self._ensure_services_initialized()
        try:
            if not self.quality_monitor or not hasattr(self.quality_monitor, 'quality_history'):
                self.last_anomaly_error = 'quality_monitor_unavailable'
                return []

            anomalies = []

            # 遍历质量历史，找出质量差的记录
            for data_key, history in self.quality_monitor.quality_history.items():
                for report in list(history)[-10:]:  # 最近10条
                    if report.quality_level.value in ['poor', 'critical']:
                        for issue in report.issues:
                            anomalies.append({
                                "time": issue.timestamp,
                                "source": data_key.split('_')[0] if '_' in data_key else "System",
                                "datatype": data_key.split('_')[1] if '_' in data_key else "Unknown",
                                "severity": self._map_severity(issue.severity),
                                "type": issue.metric.value,
                                "description": issue.description,
                                "impact": self._map_severity(issue.severity)
                            })

            # No anomalies in history != proven healthy (monitor may
            # never have run): return empty, UI shows 未接入/无记录.
            if not anomalies:
                return []

            return anomalies[:20]  # 返回最近20条

        except Exception as e:
            logger.error(f"获取异常记录失败: {e}")
            return []

    def _map_severity(self, severity: str) -> str:
        """映射严重程度"""
        mapping = {
            'critical': '严重',
            'high': '警告',
            'medium': '一般',
            'low': '轻微'
        }
        return mapping.get(severity.lower(), severity)


# 单例实例
_real_data_provider = None


def get_real_data_provider() -> RealDataQualityProvider:
    """获取真实数据提供者单例"""
    global _real_data_provider
    if _real_data_provider is None:
        _real_data_provider = RealDataQualityProvider()
    return _real_data_provider
