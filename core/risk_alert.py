import math as _math
import copy as _copy
import pandas as pd
from typing import Dict, List, Optional
from datetime import datetime
from loguru import logger

class RiskAlertSystem:
    def __init__(self):
        from collections import deque as _dq
        self.alert_history = _dq(maxlen=1000)
        self.last_unknown_count = 0
        self.last_check_error = None
        self._control_cooldown = {}
        self.last_cooldown_overflow = None
        self.control_cooldown_seconds = 300
        self.last_cooldown_config_error = None
        self.max_metric_age_seconds = 900  # 指标时间戳新鲜上限
        self.last_metrics_stale = False
        self.alert_levels = {
            'low': {'threshold': 0.3, 'action': 'monitor'},
            'medium': {'threshold': 0.5, 'action': 'reduce_position'},
            'high': {'threshold': 0.7, 'action': 'stop_trading'},
            'critical': {'threshold': 0.9, 'action': 'emergency_liquidation'}
        }
        self.risk_controls = {
            'monitor': self._monitor_risk,
            'reduce_position': self._reduce_position,
            'stop_trading': self._stop_trading,
            'emergency_liquidation': self._emergency_liquidation
        }

    @staticmethod
    def _fin(v):
        return isinstance(v,(int,float)) and not isinstance(v,bool) and _math.isfinite(v)

    def check_risk_alerts(self, risk_metrics: Dict) -> List[Dict]:
        """检查风险指标并生成预警"""
        if not isinstance(risk_metrics, dict):
            self.last_unknown_count = 7
            self.last_check_error = 'risk_metrics非dict'
            return []
        alerts = []
        risk_metrics = dict(risk_metrics)
        for _k in ('market_risk','sector_risk','liquidity_risk','correlation_risk','tail_risk'):
            if _k in risk_metrics and not isinstance(risk_metrics[_k], dict):
                risk_metrics[_k] = {}
        def _safe(fn, arg):
            try:
                return fn(arg) or []
            except Exception as e:
                self.last_check_error = str(e)
                return []
        # 检查市场风险
        market_alerts = _safe(self._check_market_risk, risk_metrics.get('market_risk', {}))
        alerts.extend(market_alerts)

        # 检查行业风险
        sector_alerts = _safe(self._check_sector_risk, risk_metrics.get('sector_risk', {}))
        alerts.extend(sector_alerts)

        # 检查流动性风险
        liquidity_alerts = _safe(self._check_liquidity_risk, risk_metrics.get('liquidity_risk', {}))
        alerts.extend(liquidity_alerts)

        # 检查VaR和ES
        try:
            var_alerts = self._check_var_es(risk_metrics.get('var'), risk_metrics.get('es')) or []
        except Exception as e:
            self.last_check_error = str(e); var_alerts = []
        alerts.extend(var_alerts)
        # 缺失指标计数 unknown, 不以 0 冒充已评估
        def _bad(v):
            if v is None: return True
            if isinstance(v, dict):
                if not v: return True
                return any(not self._fin(x) for x in v.values()
                           if not isinstance(x, dict)) or any(
                    not self._fin(y) for x in v.values() if isinstance(x, dict)
                    for y in x.values())
            return not self._fin(v)
        _required = {'market_risk':('beta','sharpe_ratio'),'sector_risk':('herfindahl_index',),
                     'liquidity_risk':('volume_volatility','avg_spread'),
                     'correlation_risk':('avg_correlation',),'tail_risk':('extreme_loss_prob',)}
        _ranges = {'herfindahl_index':(0,1),'avg_spread':(0,None),'volume_volatility':(0,None),
                   'avg_correlation':(-1,1),'extreme_loss_prob':(0,1),'beta':(-10,10),
                   'sharpe_ratio':(-20,20)}
        def _in_range(name,v):
            if not self._fin(v): return False
            lo,hi=_ranges.get(name,(None,None))
            return (lo is None or v>=lo) and (hi is None or v<=hi)
        def _unknown(k):
            v = risk_metrics.get(k)
            if k in _required:
                # 必填逐个核存在+有限+范围,缺任一即未评估,不以任一有限冒充
                return not isinstance(v, dict) or not all(_in_range(r, v.get(r)) for r in _required[k])
            if k in ('var','es'):
                return not (self._fin(v) and v>=0)
            return _bad(v)
        self.last_unknown_count = sum(
            1 for k in ('market_risk','sector_risk','liquidity_risk','var','es','correlation_risk','tail_risk')
            if _unknown(k))

        # 检查相关性风险
        correlation_alerts = _safe(self._check_correlation_risk, risk_metrics.get('correlation_risk', {}))
        alerts.extend(correlation_alerts)

        # 检查尾部风险
        tail_alerts = _safe(self._check_tail_risk, risk_metrics.get('tail_risk', {}))
        alerts.extend(tail_alerts)

        # 指标时间戳必填限新鲜:按告警所属分节判定,分节缺戳不得被
        # 顶层新鲜掩盖;无关分节陈旧不连坐已新鲜分节的处置
        _stale = self._metrics_stale(risk_metrics)
        self.last_metrics_stale = _stale
        if _stale:
            self.last_unknown_count += 1
            self.last_check_error = 'risk_metrics_timestamp_missing_or_stale'
        _section_stale = {k: self._section_stale(risk_metrics, k)
                          for k in ('market_risk', 'sector_risk',
                                    'liquidity_risk', 'correlation_risk',
                                    'tail_risk')}
        _top_stale = self._section_stale(risk_metrics, None)
        # 账户身份透传:无账户只告警不发布处置,标scope=unknown
        _acct_raw = risk_metrics.get('account_id')
        if isinstance(_acct_raw, str) and _acct_raw.strip():
            _acct = _acct_raw.strip()
        elif isinstance(_acct_raw, int) and not isinstance(_acct_raw, bool):
            _acct = str(_acct_raw)
        else:
            _acct = None
        # 身份互核:顶层/分节 account 与 symbol 身份冲突只告警不处置
        _acct_vals = set()
        _sym_vals = []
        for _src in [risk_metrics] + [risk_metrics.get(_k) for _k in self._SECTIONS]:
            if isinstance(_src, dict):
                for _ak in ('account_id', 'owner_id', 'user_id'):
                    _av = _src.get(_ak)
                    if _av not in (None, '') and not isinstance(_av, bool):
                        _acct_vals.add(str(_av).strip())
                for _sk in ('symbol', 'code', 'stock_code', 'ts_code'):
                    if _src.get(_sk) not in (None, ''):
                        _sym_vals.append(_src.get(_sk))
        _identity_conflict = len(_acct_vals) > 1
        if _sym_vals:
            from core.symbol_identity import identity_conflict as _ic_ra
            _identity_conflict = _identity_conflict or _ic_ra(_sym_vals)
        self.last_identity_conflict = bool(_identity_conflict)
        for _a in alerts:
            _a['account_id'] = _acct
            _a['scope'] = _acct if _acct else 'unknown'
            _a_stale = _section_stale.get(_a.get('type'), _top_stale)
            _a['metrics_stale'] = _a_stale
            _a['identity_conflict'] = bool(_identity_conflict)
            if _a_stale or not _acct or _identity_conflict:
                _a['action_delivered'] = False
        # 执行风险控制措施(逐告警按所属分节新鲜度拦处置;
        # 无账户在_execute内拦处置级)
        self._execute_risk_controls(alerts)

        # 记录预警历史
        self._record_alerts(alerts)

        return alerts

    def _check_market_risk(self, market_risk: Dict) -> List[Dict]:
        """检查市场风险指标"""
        alerts = []

        # 检查Beta
        if self._fin(market_risk.get('beta')) and 1.5 < abs(market_risk['beta']) <= 10:
            alerts.append({
                'type': 'market_risk',
                'metric': 'beta',
                'value': market_risk['beta'],
                'level': 'high',
                'message': '投资组合Beta值过高，市场风险较大'
            })

        # 检查夏普比率
        if self._fin(market_risk.get('sharpe_ratio')) and -20 <= market_risk['sharpe_ratio'] < 0.5:
            alerts.append({
                'type': 'market_risk',
                'metric': 'sharpe_ratio',
                'value': market_risk['sharpe_ratio'],
                'level': 'medium',
                'message': '夏普比率偏低，风险调整后收益不理想'
            })

        return alerts

    def _check_sector_risk(self, sector_risk: Dict) -> List[Dict]:
        """检查行业风险指标"""
        alerts = []

        # 检查行业集中度
        if self._fin(sector_risk.get('herfindahl_index')) and 0.3 < sector_risk['herfindahl_index'] <= 1:
            alerts.append({
                'type': 'sector_risk',
                'metric': 'herfindahl_index',
                'value': sector_risk['herfindahl_index'],
                'level': 'high',
                'message': '行业集中度过高，分散化不足'
            })

        # 检查单一行业暴露(非dict不整组吞掉集中度告警)
        _exp = sector_risk.get('sector_exposure', {})
        if not isinstance(_exp, dict):
            _exp = {}
        _over = [(sec, e) for sec, e in _exp.items()
                 if self._fin(e) and 0.3 < abs(e) <= 1]
        _over.sort(key=lambda kv: -abs(kv[1]))
        for sector, exposure in _over[:50]:
            alerts.append({
                'type': 'sector_risk',
                'metric': 'sector_exposure',
                'value': exposure,
                'level': 'medium',
                'message': f'{sector}行业暴露度过高'
            })
        if len(_over) > 50:
            alerts.append({
                'type': 'sector_risk', 'metric': 'sector_exposure_truncated',
                'value': len(_over), 'level': 'medium',
                'message': f'行业暴露超限共{len(_over)}项,仅列前50项(截断披露)',
                'truncated': True, 'total_over': len(_over)})
        self.last_sector_exposure_total = len(_exp)
        self.last_sector_exposure_over = len(_over)
        return alerts

    def _check_liquidity_risk(self, liquidity_risk: Dict) -> List[Dict]:
        """检查流动性风险指标"""
        alerts = []

        # 检查成交量波动率
        if self._fin(liquidity_risk.get('volume_volatility')) and 0.5 < liquidity_risk['volume_volatility'] <= 10:
            alerts.append({
                'type': 'liquidity_risk',
                'metric': 'volume_volatility',
                'value': liquidity_risk['volume_volatility'],
                'level': 'medium',
                'message': '成交量波动率过高，流动性风险增加'
            })

        # 检查买卖价差
        if self._fin(liquidity_risk.get('avg_spread')) and 0.01 < liquidity_risk['avg_spread'] <= 1:
            alerts.append({
                'type': 'liquidity_risk',
                'metric': 'avg_spread',
                'value': liquidity_risk['avg_spread'],
                'level': 'high',
                'message': '买卖价差过大，交易成本增加'
            })

        return alerts

    def _check_var_es(self, var: float, es: float) -> List[Dict]:
        """检查VaR和ES指标"""
        alerts = []

        # 检查VaR
        if self._fin(var) and 0.05 < var <= 1:  # 全仓口径:带符号损失正数=亏损,越域不处置
            alerts.append({
                'type': 'var_es',
                'metric': 'var',
                'value': var,
                'level': 'high',
                'message': 'VaR值超过阈值，潜在损失风险较大'
            })

        # 检查ES
        if self._fin(es) and 0.07 < es <= 1:
            alerts.append({
                'type': 'var_es',
                'metric': 'es',
                'value': es,
                'level': 'critical',
                'message': '预期损失超过阈值，极端风险较大'
            })

        return alerts

    def _check_correlation_risk(self, correlation_risk: Dict) -> List[Dict]:
        """检查相关性风险指标"""
        alerts = []

        # 检查平均相关性
        if self._fin(correlation_risk.get('avg_correlation')) and 0.7 < abs(correlation_risk['avg_correlation']) <= 1:
            alerts.append({
                'type': 'correlation_risk',
                'metric': 'avg_correlation',
                'value': correlation_risk['avg_correlation'],
                'level': 'high',
                'message': '资产间相关性过高，分散化效果不佳'
            })

        return alerts

    def _check_tail_risk(self, tail_risk: Dict) -> List[Dict]:
        """检查尾部风险指标"""
        alerts = []

        # 检查峰度
        if self._fin(tail_risk.get('kurtosis')) and 3 < tail_risk['kurtosis'] <= 1000:
            alerts.append({
                'type': 'tail_risk',
                'metric': 'kurtosis',
                'value': tail_risk['kurtosis'],
                'level': 'medium',
                'message': '收益分布峰度过高，尾部风险增加'
            })

        # 检查极端损失概率
        if self._fin(tail_risk.get('extreme_loss_prob')) and 0.1 < tail_risk['extreme_loss_prob'] <= 1:
            alerts.append({
                'type': 'tail_risk',
                'metric': 'extreme_loss_prob',
                'value': tail_risk['extreme_loss_prob'],
                'level': 'high',
                'message': '极端损失概率过高，需要加强风险控制'
            })

        return alerts

    _TIME_KEYS = ('timestamp', 'as_of', 'updated_at')
    _SECTIONS = ('market_risk', 'sector_risk', 'liquidity_risk',
                 'correlation_risk', 'tail_risk')

    def _stamp_age(self, _ts):
        """单戳年龄秒;不可解析/非有限返回 None。"""
        from datetime import datetime as _dt, timezone as _tz
        try:
            if isinstance(_ts, bool):
                return None
            if isinstance(_ts, (int, float)):
                if not _math.isfinite(_ts):
                    return None
                _v = float(_ts)
                if _v > 1e12:  # 毫秒epoch
                    _v /= 1000.0
                _when = _dt.fromtimestamp(_v, tz=_tz.utc).replace(tzinfo=None)
                _now = _dt.now(_tz.utc).replace(tzinfo=None)
            elif isinstance(_ts, str):
                _when = _dt.fromisoformat(_ts.strip().replace('Z', '+00:00'))
                _now = _dt.now(_when.tzinfo) if _when.tzinfo else _dt.now()
            elif isinstance(_ts, _dt):
                _when = _ts
                _now = _dt.now(_when.tzinfo) if _when.tzinfo else _dt.now()
            else:
                return None
        except Exception:
            return None
        return (_now - _when).total_seconds()

    def _source_stale(self, _src) -> bool:
        """单源(顶层或分节):全部时间键逐一校验互核,任一缺失到
        无戳/陈旧/未来/不可解析即 stale,不只看第一个时间键。"""
        _max_age = getattr(self, 'max_metric_age_seconds', 900)
        if isinstance(_max_age, bool) or not isinstance(_max_age, (int, float)) \
                or not _math.isfinite(_max_age) or _max_age <= 0:
            return True
        if not isinstance(_src, dict):
            return True
        _ages = []
        for _tk in self._TIME_KEYS:
            if _tk in _src and _src.get(_tk) is not None:
                _age = self._stamp_age(_src.get(_tk))
                if _age is None or _age < -60 or _age > float(_max_age):
                    return True
                _ages.append(_age)
        return not _ages

    def _section_stale(self, risk_metrics: Dict, section) -> bool:
        """分节新鲜度:section=None 为顶层(var/es)。分节须自带
        新鲜戳,顶层新鲜不得掩盖分节缺戳/陈旧。"""
        if not isinstance(risk_metrics, dict):
            return True
        if section is None:
            return self._source_stale(risk_metrics)
        return self._source_stale(risk_metrics.get(section))

    def _metrics_stale(self, risk_metrics: Dict) -> bool:
        """整体披露:顶层或任一带数据分节缺戳/陈旧即 True。
        空分节不参与处置,不连坐;处置拦截按 _section_stale 逐节。"""
        if not isinstance(risk_metrics, dict):
            return True
        if self._source_stale(risk_metrics):
            return True
        for _k in self._SECTIONS:
            _src = risk_metrics.get(_k)
            if isinstance(_src, dict) and any(
                    _kk not in self._TIME_KEYS and _vv is not None
                    for _kk, _vv in _src.items()):
                if self._source_stale(_src):
                    return True
        return False

    def _cooldown_seconds(self, alert=None):
        """control_cooldown_seconds 使用前校验(迭代215):须有限
        非负数值,非法(负/NaN/Inf/bool/字符串)回退默认 300 并
        披露,不让负冷却变成永不冷却重复处置、NaN 比较恒假。"""
        _v = getattr(self, 'control_cooldown_seconds', 300)
        if isinstance(_v, bool) or not isinstance(_v, (int, float)) \
                or not _math.isfinite(_v) or _v < 0:
            self.last_cooldown_config_error = (
                f'control_cooldown_seconds非法回退300: {_v!r}')
            if isinstance(alert, dict):
                alert['cooldown_config_invalid'] = True
                alert['cooldown_seconds_used'] = 300
            return 300.0
        self.last_cooldown_config_error = None
        return float(_v)

    def _execute_risk_controls(self, alerts: List[Dict]):
        """执行风险控制措施(同指标同级同账户冷却内不重复处置)"""
        import time as _time
        _now = _time.time()
        _cooldown = self._cooldown_seconds()
        for alert in alerts:
            level = alert['level']
            # 无账户/陈旧指标:只告警不发布处置(medium及以上),low监控可发
            if level in ('medium', 'high', 'critical') and (
                    alert.get('metrics_stale') or not alert.get('account_id')
                    or alert.get('identity_conflict')):
                alert['scope'] = alert.get('scope') or 'unknown'
                alert['action_delivered'] = False
                alert['action_suppressed_unknown_scope'] = True
                continue
            if alert.get('metrics_stale'):
                alert['action_delivered'] = False
                alert['action_suppressed_stale'] = True
                continue
            action = self.alert_levels[level]['action']
            if level in ('medium', 'high', 'critical'):
                _key = (alert.get('type'), alert.get('metric'), level,
                        alert.get('account_id'))
                _last = self._control_cooldown.get(_key)
                _cooldown = self._cooldown_seconds(alert)
                if _last is not None and not (0 <= _now - _last < _cooldown) and _now < _last:
                    self._control_cooldown.pop(_key, None)  # 未来冷却戳毒化清除
                    _last = None
                if _last is not None and 0 <= _now - _last < _cooldown:
                    alert['action_delivered'] = False
                    alert['action_suppressed_cooldown'] = True
                    continue
                alert['_cooldown_key'] = _key  # 送达成功后才写冷却
            self.risk_controls[action](alert)
            _ck = alert.pop('_cooldown_key', None)
            if _ck is not None and alert.get('action_delivered'):
                self._record_cooldown(_ck, _now, alert)

    # 冷却表硬上限:新鲜键洪水不得无界增长(旧逻辑超1000只清过期,
    # 全新鲜时表无限涨)。满时先清过期/未来戳,再淘汰最旧的非
    # critical 键;全是 critical 时拒绝记录新键并披露——已记录的
    # critical 冷却不被挤掉(防重复紧急处置),新告警本次处置照常
    # 送达,只是无冷却记录,下次同键会再处置,须靠披露可见。
    _COOLDOWN_MAX_KEYS = 1000

    def _record_cooldown(self, key, now, alert):
        if key not in self._control_cooldown:
            # 过期/未来戳先清,不占名额
            self._control_cooldown = {
                k: v for k, v in self._control_cooldown.items()
                if 0 <= now - v < self._cooldown_seconds(alert)}
            while len(self._control_cooldown) >= self._COOLDOWN_MAX_KEYS:
                _non_critical = [k for k in self._control_cooldown
                                 if not (isinstance(k, tuple) and len(k) > 2
                                         and k[2] == 'critical')]
                if not _non_critical:
                    alert['cooldown_not_recorded'] = True
                    alert['cooldown_table_full_critical'] = True
                    self.last_cooldown_overflow = (
                        f'冷却表满{len(self._control_cooldown)}键全critical,'
                        f'新键未记录:{key!r}')
                    logger.warning(self.last_cooldown_overflow)
                    return
                _oldest = min(_non_critical,
                              key=lambda k: self._control_cooldown[k])
                del self._control_cooldown[_oldest]
                alert['cooldown_evicted_noncritical'] = True
        self._control_cooldown[key] = now

    def _publish_risk(self, alert: Dict, event: str, **kw):
        # 回执必查:无订阅者/处理失败/去重吞没不得当已触发
        from core.events.event_bus import get_event_bus
        try:
            receipt = get_event_bus().publish(event, alert=alert,
                                              timestamp=datetime.now(), **kw)
        except Exception as e:
            receipt = {'published': False, 'handlers': 0, 'errors': 1,
                       'deduplicated': False, 'error': str(e)}
        from core.bool_parsing import receipt_delivered as _rd
        delivered = _rd(receipt)
        alert['action_delivered'] = delivered
        alert['action_receipt'] = receipt
        if not delivered:
            self.last_action_error = f'{event}未送达:{receipt}'
            logger.critical(f"风控事件未送达(无订阅者/失败/去重): {event} {receipt}")
        return receipt

    def _monitor_risk(self, alert: Dict):
        logger.warning(f"风险监控: {alert['message']}")
        self._publish_risk(alert, 'risk.monitor')

    def _reduce_position(self, alert: Dict):
        logger.warning(f"触发减仓: {alert}")
        self._publish_risk(alert, 'risk.reduce_position',
                           reduce_ratio=alert.get('reduce_ratio', 0.5))

    def _stop_trading(self, alert: Dict):
        logger.critical(f"触发停止交易: {alert}")
        self._publish_risk(alert, 'risk.stop_trading', account_id=alert.get('account_id'),
                           duration_minutes=alert.get('duration', 30))

    def _emergency_liquidation(self, alert: Dict):
        logger.critical(f"触发紧急平仓: {alert}")
        self._publish_risk(alert, 'risk.emergency_liquidation', account_id=alert.get('account_id'))

    def _record_alerts(self, alerts: List[Dict]):
        """记录预警历史"""
        for alert in alerts:
            self.alert_history.append({
                'timestamp': datetime.now(),
                'alert': _copy.deepcopy(alert)
            })

    def get_alert_history(self, start_time: Optional[datetime] = None,
                          end_time: Optional[datetime] = None) -> List[Dict]:
        """获取预警历史记录"""
        return _copy.deepcopy([record for record in self.alert_history
                if (start_time is None or record['timestamp'] >= start_time)
                and (end_time is None or record['timestamp'] <= end_time)])

    def analyze_alert_history(self) -> Dict:
        """分析预警历史:空历史显式未评估,不返裸 {} 冒充无风险。"""
        _history = getattr(self, 'alert_history', None) or []
        if not _history:
            return {'assessed': False, 'degraded': True, 'total': 0,
                    'total_alerts': 0, 'alert_counts': {},
                    'level_counts': {}, 'bad_count': 0}
        alert_counts = {}
        level_counts = {}
        _bad = 0
        for record in _history:
            _alert = record.get('alert') if isinstance(record, dict) else None
            if not isinstance(_alert, dict):
                _bad += 1
                continue
            alert_type = _alert.get('type') or 'unknown'
            level = _alert.get('level') or 'unknown'
            alert_counts[alert_type] = alert_counts.get(alert_type, 0) + 1
            level_counts[level] = level_counts.get(level, 0) + 1
        return {
            'assessed': _bad == 0,
            'degraded': _bad > 0,
            'alert_counts': alert_counts,
            'level_counts': level_counts,
            'total': len(_history),
            'total_alerts': len(_history),
            'bad_count': _bad,
        }
