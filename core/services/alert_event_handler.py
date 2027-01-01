from loguru import logger
"""
告警事件处理器

监听系统告警事件，将其转换为告警历史记录
"""

import json
import os
import threading
from datetime import datetime
from typing import Dict, Any, List

from core.services.alert_deduplication_service import (
    get_alert_deduplication_service, AlertMessage, AlertLevel
)

from core.cache_freshness import is_fresh_dt
from core.services.external_alert_channels_service import (
    get_alert_manager, AlertMessage as ExternalAlertMessage
)


class AlertEventHandler:
    """告警事件处理器"""

    def __init__(self):
        self.alert_service = get_alert_deduplication_service()
        self.alert_history_file = None
        self.external_alert_manager = get_alert_manager()
        self._init_history_file()
        # R292: 告警节流表 — 同类别+指标窗口内只放行一次, 解决资源阈值告警
        # 每秒重复 (消息内嵌实时数值 → 去重指纹每秒变化, 见 _dispatch_alert)
        self._alert_throttle: Dict[str, datetime] = {}
        self._throttle_lock = threading.Lock()

    def _init_history_file(self):
        """初始化告警历史文件"""
        try:
            config_dir = os.path.join(os.path.dirname(__file__), '..', '..', 'config')
            os.makedirs(config_dir, exist_ok=True)
            self.alert_history_file = os.path.join(config_dir, 'alert_history.json')
        except Exception as e:
            logger.error(f"初始化告警历史文件失败: {e}")

    async def _send_external_alert(self, alert: AlertMessage):
        """
        发送外部告警

        Args:
            alert: 告警消息
        """
        try:
            # 指标字段统一存放于 metadata (R242-A-002): AlertMessage 本体无 metric_name 等字段
            meta = alert.metadata or {}
            external_alert = ExternalAlertMessage(
                alert_id=alert.id,
                component=alert.category,
                metric_name=meta.get('metric_name') or "unknown",
                current_value=meta.get('current_value') or 0.0,
                threshold_value=meta.get('threshold_value') or 0.0,
                severity=alert.level.value,
                message=alert.message,
                timestamp=alert.timestamp,
                metadata={
                    "recommendation": meta.get('recommendation', ''),
                    "category": alert.category
                }
            )

            # 发送到所有外部告警渠道
            results = await self.external_alert_manager.send_alert(external_alert)

            # 记录发送结果:渠道回执 strict_bool,字符串"false"不算送达
            from core.bool_parsing import strict_bool as _sb
            if not isinstance(results, dict):
                results = {}
            success_count = sum(1 for success in results.values() if _sb(success))
            total_count = len(results)
            if total_count == 0 or success_count == 0:
                logger.error(f"外部告警送达失败: {success_count}/{total_count} 渠道成功")
                self.last_external_alert_error = f"delivered {success_count}/{total_count}"
            else:
                self.last_external_alert_error = None
                logger.info(f"外部告警发送完成: {success_count}/{total_count} 渠道成功")

            return results

        except Exception as e:
            logger.error(f"发送外部告警失败: {e}")
            self.last_external_alert_error = str(e)
            return {'delivered': 0, 'error': str(e)}

    def _coerce_timestamp(self, value: Any):
        """时间戳统一为 datetime;不可解析/bool/非有限/未来/纪元零返 None。

        坏戳不洗成 now 冒充新鲜,调用方以 stale_unknown 披露。"""
        import math
        from datetime import timedelta, timezone
        _now = datetime.now()
        _limit = _now + timedelta(seconds=300)  # 容忍小幅时钟偏差
        try:
            if isinstance(value, bool) or value is None:
                return None
            if isinstance(value, datetime):
                if value != value:  # NaT
                    return None
                _v = value.replace(tzinfo=None) if value.tzinfo else value
                # 带时区先转本地墙钟再比,避免直接剥 tz 误判未来
                if value.tzinfo:
                    _v = value.astimezone().replace(tzinfo=None)
                return _v if _v <= _limit else None
            if isinstance(value, (int, float)):
                if not math.isfinite(value) or value <= 0:
                    return None
                _v = datetime.fromtimestamp(value)
                return _v if _v <= _limit else None
            if isinstance(value, str) and value.strip():
                _s = value.strip()
                try:
                    _v = datetime.fromisoformat(_s.replace('Z', '+00:00'))
                except ValueError:
                    return None
                if _v.tzinfo:
                    _v = _v.astimezone().replace(tzinfo=None)
                return _v if _v <= _limit else None
        except (ValueError, OSError, OverflowError):
            return None
        return None

    def _timestamp_meta(self, value: Any) -> Dict[str, Any]:
        _ts = self._coerce_timestamp(value)
        if _ts is None:
            return {'timestamp': None, 'timestamp_status': 'stale_unknown'}
        return {'timestamp': _ts.isoformat(), 'timestamp_status': 'ok'}

    def _send_external_alert_async(self, alert: AlertMessage) -> None:
        """异步发送外部告警 (R242-A-002 新增, 供新 handler 复用)"""
        try:
            import asyncio
            # R292 修复: asyncio.run() 替代 get_event_loop()。
            # 旧实现 (L94 get_event_loop) 在子线程 (resource_service.py:35 的
            # Thread-8) 同步执行时, Python 3.10+ 子线程无当前事件循环必然抛
            # RuntimeError, 被 except 吞掉 → 外部告警从未发出且每秒刷屏。
            # asyncio.run 为当前子线程临时创建并关闭 loop, 不依赖既有循环;
            # 告警为低频事件, 每次创建 loop 开销可忽略。
            _results = asyncio.run(self._send_external_alert(alert))
            # 全渠道失败/零渠道/异常回执不得报 True(节流占位须回滚重试)
            from core.bool_parsing import strict_bool as _sb
            if isinstance(_results, dict) and _results and \
                    any(_sb(v) for v in _results.values()):
                return True
            if not getattr(self, 'last_external_alert_error', None):
                self.last_external_alert_error = 'external alert delivered 0 channels'
            return False
        except Exception as e:
            logger.warning(f"发送外部告警失败: {e}")
            self.last_external_alert_error = str(e)
            return False

    def _is_throttled(self, category: str, metric_name: str,
                      window_seconds: int = 300, level=None, source: str = '') -> bool:
        """节流键含level/source:级别升级不被低级别抑制。占位后失败须回滚。"""
        key = f"{category}:{metric_name or 'unknown'}:{getattr(level, 'value', level)}:{source}"
        now = datetime.now()
        with self._throttle_lock:
            # 过期清理+容量上限,防无界
            if len(self._alert_throttle) > 1024:
                for _k in [k for k, v in self._alert_throttle.items()
                           if not is_fresh_dt(v, window_seconds, now=now)]:
                    del self._alert_throttle[_k]
                while len(self._alert_throttle) > 1024:
                    self._alert_throttle.pop(next(iter(self._alert_throttle)))
            last = self._alert_throttle.get(key)
            if last is not None and is_fresh_dt(last, window_seconds, now=now):
                return True
            self._alert_throttle[key] = now
            return False

    def _unthrottle(self, category, metric_name, level=None, source=''):
        key = f"{category}:{metric_name or 'unknown'}:{getattr(level, 'value', level)}:{source}"
        with self._throttle_lock:
            self._alert_throttle.pop(key, None)

    def _dispatch_alert(self, level, category: str, message: str, source: str,
                        metadata: Dict[str, Any] = None) -> None:
        """统一告警分发:节流占位→处理/发送,失败或去重回滚占位不静默抑制。"""
        metadata = metadata or {}
        _metric = metadata.get('metric_name')
        # 响应时间按操作区分,不同操作不共用节流键
        if _metric == 'response_time' and metadata.get('operation_name'):
            _metric = f"response_time:{metadata['operation_name']}"
        try:
            if self._is_throttled(category, _metric, level=level, source=source):
                return
            alert = self.alert_service.process_alert(
                level=level, category=category, message=message,
                source=source, metadata=metadata)
            if alert is None:
                self._unthrottle(category, _metric, level=level, source=source)
                return
            self._save_alert_to_file(alert)
            logger.info(f"处理告警: {message}")
            if self._send_external_alert_async(alert) is False:
                self._unthrottle(category, _metric, level=level, source=source)
        except Exception as e:
            self._unthrottle(category, _metric, level=level, source=source)
            logger.error(f"分发告警失败: {e}")

    def _resource_type_metric_name(self, resource_type) -> str:
        """ResourceType 枚举 → 标准指标名 (对齐 _get_resource_recommendation key)"""
        mapping = {
            'CPU': 'cpu_usage',
            'MEMORY': 'memory_usage',
            'DISK': 'disk_usage',
            'NETWORK': 'network_usage',
        }
        name = getattr(resource_type, 'name', str(resource_type or 'unknown')).upper()
        return mapping.get(name, name.lower())

    def _resource_type_display_name(self, resource_type) -> str:
        """ResourceType 枚举 → 中文展示名 (HVD-D: 静态告警消息用)"""
        mapping = {
            'CPU': 'CPU使用率',
            'MEMORY': '内存使用率',
            'DISK': '磁盘使用率',
            'NETWORK': '网络使用率',
        }
        name = getattr(resource_type, 'name', str(resource_type or 'unknown')).upper()
        return mapping.get(name, f"{name}使用率")

    def _map_alert_severity(self, severity) -> AlertLevel:
        """AlertSeverity (resource_monitor) → AlertLevel (去重服务) 映射"""
        if severity is None:
            return AlertLevel.WARNING
        mapping = {
            'INFO': AlertLevel.INFO,
            'WARNING': AlertLevel.WARNING,
            'ERROR': AlertLevel.ERROR,
            'CRITICAL': AlertLevel.CRITICAL,
        }
        name = getattr(severity, 'name', str(severity)).upper()
        return mapping.get(name, AlertLevel.WARNING)

    def handle_resource_threshold_exceeded(self, event_data) -> None:
        """处理资源阈值超标事件

        R242-A-002 补全孤儿事件订阅: core/metrics/aggregation_service.py:307 发布
        'ResourceThresholdExceeded' (CPU/内存/磁盘任一超限), 原无订阅者 (ORPHAN_PUB)
        """
        try:
            cpu = getattr(event_data, 'cpu_percent', None)
            memory = getattr(event_data, 'memory_percent', None)
            disk = getattr(event_data, 'disk_percent', None)
            _ts_meta = self._timestamp_meta(getattr(event_data, 'timestamp', None))

            overruns = []
            if cpu is not None and float(cpu) > 80:
                overruns.append(("CPU使用率", float(cpu), 80.0))
            if memory is not None and float(memory) > 80:
                overruns.append(("内存使用率", float(memory), 80.0))
            if disk is not None and float(disk) > 90:
                overruns.append(("磁盘使用率", float(disk), 90.0))

            # HVD-D: 消息静态化——去重指纹 get_fingerprint
            # (alert_deduplication_service.py:63) = md5(category:message:source),
            # 原消息内嵌实时数值 → 指纹每秒变化 → 去重永不命中 (ERROR/CRITICAL
            # 永不去重, WARNING 需 5 条同指纹才去重), 5 分钟节流仅治标。
            # 静态消息 + 数值仅存 metadata → 指纹稳定, 窗口内同类告警真正去重。
            metric_map = {
                "CPU使用率": "cpu_usage",
                "内存使用率": "memory_usage",
                "磁盘使用率": "disk_usage",
            }
            for name, value, threshold in overruns:
                metric_name = metric_map[name]
                alert_msg = f"{name}超过阈值"
                self._dispatch_alert(
                    # R242-A-003: 资源超限即 WARNING, 原倍率重算 (ratio<1.2)
                    # 致百分比指标超限告警恒为 INFO
                    level=AlertLevel.WARNING,
                    category="系统资源",
                    message=alert_msg,
                    source="MetricsAggregationService",
                    metadata={
                        'metric_name': metric_name,
                        'current_value': value,
                        'threshold_value': threshold,
                        'recommendation': self._get_resource_recommendation(
                            metric_name),
                        **_ts_meta,
                    }
                )
        except Exception as e:
            logger.error(f"处理资源阈值告警事件失败: {e}")

    def handle_application_threshold_exceeded(self, event_data) -> None:
        """处理应用阈值超标事件

        R242-A-002 补全孤儿事件订阅: core/metrics/aggregation_service.py:339 发布
        'ApplicationThresholdExceeded' (操作耗时>5s 或执行失败), 原无订阅者 (ORPHAN_PUB)
        """
        try:
            operation_name = getattr(event_data, 'operation_name', 'unknown')
            duration = getattr(event_data, 'duration', None)
            _ws_raw = getattr(event_data, 'was_successful', None)
            from core.bool_parsing import strict_bool as _sb, is_valid_bool_value as _ivb
            # 缺失/歧义按未知(None)处理:不假报成功,也不假报失败
            was_successful = _sb(_ws_raw) if _ivb(_ws_raw) else None
            _ts_meta = self._timestamp_meta(getattr(event_data, 'timestamp', None))

            # 执行失败告警不依赖消息解析, 直接分发;未知状态单独披露
            if was_successful is None:
                self._dispatch_alert(
                    level=AlertLevel.WARNING,
                    category="应用性能",
                    message=f"操作 '{operation_name}' 执行状态未知(缺was_successful)",
                    source="MetricsAggregationService",
                    metadata={
                        'metric_name': operation_name,
                        'current_value': 0.0,
                        'threshold_value': 0.0,
                        'was_successful': None,
                        'recommendation': self._get_application_recommendation(operation_name),
                        **_ts_meta,
                    }
                )
            elif not was_successful:
                self._dispatch_alert(
                    level=AlertLevel.ERROR,
                    category="应用性能",
                    message=f"操作 '{operation_name}' 执行失败",
                    source="MetricsAggregationService",
                    metadata={
                        'metric_name': operation_name,
                        'current_value': 0.0,
                        'threshold_value': 0.0,
                        'recommendation': self._get_application_recommendation(operation_name),
                        **_ts_meta,
                    }
                )

            # 响应时间超标告警 (HVD-D: 消息静态化, 数值仅存 metadata → 指纹稳定)
            if duration is not None and float(duration) > 5.0:
                current_value = float(duration)
                threshold_value = 5.0
                self._dispatch_alert(
                    level=self._determine_alert_level(
                        current_value, threshold_value),
                    category="应用性能",
                    message=f"操作 '{operation_name}' 响应时间超过阈值",
                    source="MetricsAggregationService",
                    metadata={
                        'metric_name': 'response_time', 'operation_name': operation_name,
                        'current_value': current_value,
                        'threshold_value': threshold_value,
                        'recommendation': self._get_application_recommendation(
                            'response_time'),
                        **_ts_meta,
                    }
                )
        except Exception as e:
            logger.error(f"处理应用阈值告警事件失败: {e}")

    def handle_resource_alert_event(self, event_data) -> None:
        """处理 ResourceAlertEvent (core/performance/resource_monitor.py:448 发布)

        R242-A-002 修复命名错配: 发布端类名 'ResourceAlertEvent', 原订阅端 'ResourceAlert'
        → 告警链路断裂 (订阅方永远收不到)
        """
        try:
            alert = getattr(event_data, 'alert', None)
            if alert is None:
                logger.warning("ResourceAlertEvent 缺少 alert 字段, 跳过")
                return

            _ts_meta = self._timestamp_meta(getattr(alert, 'timestamp', None))
            resource_type = getattr(alert, 'resource_type', None)
            metric_name = self._resource_type_metric_name(resource_type)
            current_value = getattr(alert, 'current_value', 0.0)
            threshold_value = getattr(alert, 'threshold_value', 0.0)
            # HVD-D: 用标准展示名重建静态消息, 覆盖 ResourceMonitor 构造的动态
            # 文本 (内嵌实时数值 → 指纹每秒变化)。数值仅存 metadata。
            display_name = self._resource_type_display_name(resource_type)
            message = f"{display_name}超过阈值"

            self._dispatch_alert(
                # R242-A-003: 采用 ResourceAlert 权威 severity 字段,
                # 不再按 _determine_alert_level 倍率重算 (百分比指标下会降级为 INFO)
                level=self._map_alert_severity(getattr(alert, 'severity', None)),
                category="系统资源",
                message=message,
                source="ResourceMonitor",
                metadata={
                    'metric_name': metric_name,
                    'current_value': float(current_value),
                    'threshold_value': float(threshold_value),
                    'recommendation': self._get_resource_recommendation(metric_name),
                    'alert_id': getattr(alert, 'alert_id', ''),
                    **_ts_meta,
                }
            )
        except Exception as e:
            logger.error(f"处理 ResourceAlertEvent 失败: {e}")

    def _determine_alert_level(self, current_value: float, threshold_value: float) -> AlertLevel:
        """确定告警级别"""
        ratio = current_value / threshold_value if threshold_value > 0 else 1

        if ratio >= 2.0:
            return AlertLevel.CRITICAL
        elif ratio >= 1.5:
            return AlertLevel.ERROR
        elif ratio >= 1.2:
            return AlertLevel.WARNING
        else:
            return AlertLevel.INFO

    def _get_resource_recommendation(self, metric_name: str) -> str:
        """获取资源告警建议"""
        recommendations = {
            'cpu_usage': "检查CPU密集型进程，优化算法复杂度，考虑增加计算资源",
            'memory_usage': "检查内存泄漏，优化数据结构，清理不必要的缓存",
            'disk_usage': "清理临时文件，归档历史数据，扩展存储空间"
        }
        return recommendations.get(metric_name, "监控相关指标，分析具体原因")

    def _get_application_recommendation(self, metric_name: str) -> str:
        """获取应用告警建议"""
        recommendations = {
            'response_time': "优化数据库查询，减少网络延迟，使用缓存机制",
            'error_rate': "检查错误日志，增强错误处理，提高系统容错性"
        }
        return recommendations.get(metric_name, "分析应用日志，优化相关功能")

    # 同一历史文件的跨实例锁:多 handler 并发读-改-写不丢更新不撕裂
    _history_locks: Dict[str, threading.RLock] = {}
    _history_locks_guard = threading.Lock()
    _HISTORY_MAX_BYTES = 10 * 1024 * 1024
    _HISTORY_MAX_RECORDS = 1000

    @classmethod
    def _history_lock_for(cls, path: str) -> threading.RLock:
        _key = os.path.abspath(path)
        with cls._history_locks_guard:
            _lock = cls._history_locks.get(_key)
            if _lock is None:
                _lock = threading.RLock()
                cls._history_locks[_key] = _lock
            return _lock

    def _quarantine_history_file(self, reason: str):
        """损坏/超限历史隔离备份(改名保留原件),不静默覆盖销毁。"""
        try:
            _stamp = datetime.now().strftime('%Y%m%d%H%M%S%f')
            _backup = f"{self.alert_history_file}.corrupt-{_stamp}"
            os.replace(self.alert_history_file, _backup)
            self.last_history_error = f"{reason}; quarantined={_backup}"
            logger.error(f"告警历史损坏已隔离备份: {reason} -> {_backup}")
            return _backup
        except Exception as _e:
            self.last_history_error = f"{reason}; quarantine_failed={_e}"
            logger.error(f"告警历史隔离备份失败: {_e}")
            return None

    def _save_alert_to_file(self, alert: AlertMessage):
        """保存告警到文件:加锁读-改-写,tmp+fsync+os.replace 原子落盘,
        读前限大小,损坏 JSON/结构隔离备份后从空历史继续并披露。"""
        if not self.alert_history_file:
            return
        try:
            alert_dict = {
                'timestamp': alert.timestamp.strftime('%Y-%m-%d %H:%M:%S'),
                'level': self._convert_level_to_chinese(alert.level),
                'type': alert.category,
                'message': alert.message,
                'status': '已解决' if alert.is_resolved else '活跃'
            }
            with self._history_lock_for(self.alert_history_file):
                history_data = {'history': []}
                if os.path.exists(self.alert_history_file):
                    _size = os.path.getsize(self.alert_history_file)
                    if _size > self._HISTORY_MAX_BYTES:
                        self._quarantine_history_file(
                            f"history_too_large:{_size}>{self._HISTORY_MAX_BYTES}")
                    else:
                        try:
                            with open(self.alert_history_file, 'r', encoding='utf-8') as f:
                                _raw = f.read(self._HISTORY_MAX_BYTES + 1)
                            if len(_raw.encode('utf-8')) > self._HISTORY_MAX_BYTES:
                                raise ValueError('history_too_large_on_read')
                            _loaded = json.loads(_raw) if _raw.strip() else {'history': []}
                            if not isinstance(_loaded, dict) \
                                    or not isinstance(_loaded.get('history'), list) \
                                    or any(not isinstance(x, dict)
                                           for x in _loaded['history']):
                                raise ValueError('history_shape_invalid')
                            history_data = _loaded
                        except Exception as _e:
                            self._quarantine_history_file(f"history_corrupt:{_e}")
                            history_data = {'history': []}
                history_data['history'].append(alert_dict)
                if len(history_data['history']) > self._HISTORY_MAX_RECORDS:
                    history_data['history'] = \
                        history_data['history'][-self._HISTORY_MAX_RECORDS:]
                _dir = os.path.dirname(os.path.abspath(self.alert_history_file))
                os.makedirs(_dir, exist_ok=True)
                _tmp = os.path.join(
                    _dir, f".{os.path.basename(self.alert_history_file)}."
                          f"{os.getpid()}.{threading.get_ident()}.tmp")
                try:
                    with open(_tmp, 'w', encoding='utf-8') as f:
                        json.dump(history_data, f, ensure_ascii=False, indent=2)
                        f.flush()
                        os.fsync(f.fileno())
                    os.replace(_tmp, self.alert_history_file)
                    # 目录 fsync 保证 rename 落盘(不支持的平台忽略)
                    try:
                        _dfd = os.open(_dir, os.O_RDONLY)
                        try:
                            os.fsync(_dfd)
                        finally:
                            os.close(_dfd)
                    except OSError:
                        pass
                finally:
                    try:
                        if os.path.exists(_tmp):
                            os.unlink(_tmp)
                    except OSError:
                        pass
        except Exception as e:
            self.last_history_error = str(e)
            logger.error(f"保存告警到文件失败: {e}")

    def _convert_level_to_chinese(self, level: AlertLevel) -> str:
        """转换告警级别为中文"""
        level_mapping = {
            AlertLevel.INFO: '信息',
            AlertLevel.WARNING: '警告',
            AlertLevel.ERROR: '错误',
            AlertLevel.CRITICAL: '严重'
        }
        return level_mapping.get(level, '未知')


# 全局处理器实例
_alert_event_handler = None


def get_alert_event_handler() -> AlertEventHandler:
    """获取告警事件处理器实例"""
    global _alert_event_handler
    if _alert_event_handler is None:
        _alert_event_handler = AlertEventHandler()
    return _alert_event_handler


def register_alert_handlers(event_bus):
    """注册告警事件处理器到事件总线"""
    try:
        handler = get_alert_event_handler()

        # R242-B-002 修复 (2026-08-04): 移除死代码孤儿订阅 "ResourceAlert"/"ApplicationAlert"
        # Why: 全项目 0 发布方 (types.py 中同名类在 R243-C 已删除, 原资源监控发布的是
        #      ResourceAlertEvent 类名), 对应 handler 为死代码, 且旧 dict 分支
        #      process_alert(alert) 传对象必 TypeError。删除死订阅 + 死 handler (原 L79-223)。

        # R242-A-002 修复 (2026-08-04): 补全孤儿告警事件订阅, 闭合告警调用链
        # Why: aggregation_service 发布 ResourceThresholdExceeded/ApplicationThresholdExceeded
        #      (aggregation_service.py:313/345), resource_monitor 发布 ResourceAlertEvent
        #      (resource_monitor.py:453) — 均无订阅者 (ORPHAN_PUB), 告警链路断裂
        event_bus.subscribe(
            "ResourceThresholdExceeded", handler.handle_resource_threshold_exceeded)
        event_bus.subscribe(
            "ApplicationThresholdExceeded", handler.handle_application_threshold_exceeded)
        event_bus.subscribe("ResourceAlertEvent", handler.handle_resource_alert_event)

        logger.info("告警事件处理器已注册到事件总线")

    except Exception as e:
        logger.error(f"注册告警事件处理器失败: {e}")
