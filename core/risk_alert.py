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
        self.control_cooldown_seconds = 300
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

        # 指标时间戳必填限新鲜:缺失/陈旧/未来只告警不发布处置
        _stale = self._metrics_stale(risk_metrics)
        self.last_metrics_stale = _stale
        if _stale:
            self.last_unknown_count += 1
            self.last_check_error = 'risk_metrics_timestamp_missing_or_stale'
        # 账户身份透传:无账户只告警不发布处置,标scope=unknown
        _acct_raw = risk_metrics.get('account_id')
        if isinstance(_acct_raw, str) and _acct_raw.strip():
            _acct = _acct_raw.strip()
        elif isinstance(_acct_raw, int) and not isinstance(_acct_raw, bool):
            _acct = str(_acct_raw)
        else:
            _acct = None
        for _a in alerts:
            _a['account_id'] = _acct
            _a['scope'] = _acct if _acct else 'unknown'
            _a['metrics_stale'] = _stale
            if _stale or not _acct:
                _a['action_delivered'] = False
        # 执行风险控制措施(陈旧指标整组不发布;无账户在_execute内拦处置级)
        if not _stale:
            self._execute_risk_controls(alerts)

        # 记录预警历史
        self._record_alerts(alerts)

        return alerts

    def _check_market_risk(self, market_risk: Dict) -> List[Dict]:
        """检查市场风险指标"""
        alerts = []

        # 检查Beta
        if self._fin(market_risk.get('beta')) and abs(market_risk['beta']) > 1.5:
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
        if self._fin(sector_risk.get('herfindahl_index')) and sector_risk['herfindahl_index'] > 0.3:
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
                 if self._fin(e) and abs(e) > 0.3]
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
        if self._fin(liquidity_risk.get('volume_volatility')) and liquidity_risk['volume_volatility'] > 0.5:
            alerts.append({
                'type': 'liquidity_risk',
                'metric': 'volume_volatility',
                'value': liquidity_risk['volume_volatility'],
                'level': 'medium',
                'message': '成交量波动率过高，流动性风险增加'
            })

        # 检查买卖价差
        if self._fin(liquidity_risk.get('avg_spread')) and liquidity_risk['avg_spread'] > 0.01:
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
        if self._fin(var) and var > 0.05:  # 全仓口径:带符号损失正数=亏损
            alerts.append({
                'type': 'var_es',
                'metric': 'var',
                'value': var,
                'level': 'high',
                'message': 'VaR值超过阈值，潜在损失风险较大'
            })

        # 检查ES
        if self._fin(es) and es > 0.07:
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
        if self._fin(correlation_risk.get('avg_correlation')) and abs(correlation_risk['avg_correlation']) > 0.7:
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
        if self._fin(tail_risk.get('kurtosis')) and tail_risk['kurtosis'] > 3:
            alerts.append({
                'type': 'tail_risk',
                'metric': 'kurtosis',
                'value': tail_risk['kurtosis'],
                'level': 'medium',
                'message': '收益分布峰度过高，尾部风险增加'
            })

        # 检查极端损失概率
        if self._fin(tail_risk.get('extreme_loss_prob')) and tail_risk['extreme_loss_prob'] > 0.1:
            alerts.append({
                'type': 'tail_risk',
                'metric': 'extreme_loss_prob',
                'value': tail_risk['extreme_loss_prob'],
                'level': 'high',
                'message': '极端损失概率过高，需要加强风险控制'
            })

        return alerts

    def _metrics_stale(self, risk_metrics: Dict) -> bool:
        """顶层(及分节)timestamp/as_of/updated_at必填且新鲜;任一陈旧即陈旧。"""
        from datetime import datetime as _dt, timedelta as _td, timezone as _tz
        _max_age = getattr(self, 'max_metric_age_seconds', 900)
        if isinstance(_max_age, bool) or not isinstance(_max_age, (int, float)) or not _math.isfinite(_max_age) or _max_age <= 0:
            return True
        _stamps = []
        for _src in [risk_metrics] + [risk_metrics.get(_k) for _k in
                     ('market_risk','sector_risk','liquidity_risk','correlation_risk','tail_risk')]:
            if isinstance(_src, dict):
                for _tk in ('timestamp', 'as_of', 'updated_at'):
                    if _src.get(_tk) is not None:
                        _stamps.append(_src.get(_tk))
                        break
        if not _stamps:
            return True
        for _ts in _stamps:
            try:
                if isinstance(_ts, (int, float)) and not isinstance(_ts, bool):
                    if not _math.isfinite(_ts):
                        return True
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
                    return True
            except Exception:
                return True
            _age = (_now - _when).total_seconds()
            if _age < -60 or _age > float(_max_age):
                return True
        return False

    def _execute_risk_controls(self, alerts: List[Dict]):
        """执行风险控制措施(同指标同级同账户冷却内不重复处置)"""
        import time as _time
        _now = _time.time()
        for alert in alerts:
            level = alert['level']
            # 无账户/陈旧指标:只告警不发布处置(medium及以上),low监控可发
            if level in ('medium', 'high', 'critical') and (
                    alert.get('metrics_stale') or not alert.get('account_id')):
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
                if _last is not None and not (0 <= _now - _last < self.control_cooldown_seconds) and _now < _last:
                    self._control_cooldown.pop(_key, None)  # 未来冷却戳毒化清除
                    _last = None
                if _last is not None and 0 <= _now - _last < self.control_cooldown_seconds:
                    alert['action_delivered'] = False
                    alert['action_suppressed_cooldown'] = True
                    continue
                alert['_cooldown_key'] = _key  # 送达成功后才写冷却
                if len(self._control_cooldown) > 1000:
                    self._control_cooldown = {k: v for k, v in self._control_cooldown.items()
                                              if _now - v < self.control_cooldown_seconds}
            self.risk_controls[action](alert)
            _ck = alert.pop('_cooldown_key', None)
            if _ck is not None and alert.get('action_delivered'):
                self._control_cooldown[_ck] = _now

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
        """分析预警历史"""
        if not self.alert_history:
            return {}

        # 统计各类型预警数量
        alert_counts = {}
        for record in self.alert_history:
            alert_type = record['alert']['type']
            alert_counts[alert_type] = alert_counts.get(alert_type, 0) + 1

        # 统计各等级预警数量
        level_counts = {}
        for record in self.alert_history:
            level = record['alert']['level']
            level_counts[level] = level_counts.get(level, 0) + 1

        return {
            'alert_counts': alert_counts,
            'level_counts': level_counts,
            'total_alerts': len(self.alert_history)
        }
