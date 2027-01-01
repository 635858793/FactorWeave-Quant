from loguru import logger
"""
选股策略核心类

实现选股策略的筛选逻辑,包括技术指标筛选、基本面筛选、资金流向筛选等
"""

import os
import pandas as pd
import numpy as np
from typing import Dict, Any, Optional, List, Union, Tuple
from datetime import datetime, timedelta
# FactorWeave-Quant已移除，使用TET框架和指标服务
# # 注释掉的原始hikyuu导入，现已完全移除
# # from hikyuu.interactive import *
# # from hikyuu.indicator import *
from core.services.unified_data_manager import UnifiedDataManager
import json
# 替换旧的指标系统导入
from core.indicator_service import calculate_indicator, get_indicator_categories, get_all_indicators_metadata


class StockScreener:
    """选股策略核心类"""

    def __init__(self, data_manager: UnifiedDataManager):
        """初始化选股策略

        Args:
            data_manager: 数据管理器实例
            # log_manager: 已迁移到Loguru日志系统
        """
        self.data_manager = data_manager
        # log_manager已迁移到Loguru

    @staticmethod
    def _freshness(kdata, params, as_of=None):
        """新鲜度门(三腿共用): 无日期/NaT/乱序/未来/超限 fail-closed。
        返回 (ok, bar_date_str, stale_days)。max_stale_days 钳 [0,30]。"""
        try:
            max_stale = int((params or {}).get('max_stale_days', 10))
        except Exception:
            max_stale = 10
        max_stale = max(0, min(30, max_stale))
        if kdata is None or kdata.empty:
            return False, None, None
        if 'date' in kdata.columns:
            dates = pd.to_datetime(kdata['date'], errors='coerce')
        elif isinstance(kdata.index, pd.DatetimeIndex):
            dates = pd.Series(kdata.index)
        else:
            return False, None, None
        dates = dates.reset_index(drop=True)
        if not len(dates) or dates.isna().any() or not dates.is_monotonic_increasing:
            return False, None, None
        last = pd.Timestamp(dates.iloc[-1]).normalize()
        ref = (pd.Timestamp(as_of).normalize() if as_of is not None
               else pd.Timestamp.now().normalize())
        stale = (ref - last).days
        if stale < 0 or stale > max_stale:
            return False, str(last.date()), stale
        return True, str(last.date()), stale

    def screen_stocks(self,
                      strategy_type: str,
                      template: str,
                      technical_params: Dict[str, Any],
                      fundamental_params: Dict[str, Any],
                      capital_params: Dict[str, Any],
                      as_of=None) -> pd.DataFrame:
        """筛选股票(as_of 截面日:技术面按日截断,基本面/资金无PIT源拒绝)

        Args:
            strategy_type: 策略类型
            template: 策略模板
            technical_params: 技术指标参数
            fundamental_params: 基本面参数
            capital_params: 资金流向参数

        Returns:
            筛选结果DataFrame
        """
        try:
            # 获取股票列表:DataFrame须抽code列,迭代列名会静默空结果
            stock_list = self.data_manager.get_stock_list()
            if hasattr(stock_list, 'columns'):
                if 'code' not in stock_list.columns:
                    raise ValueError('股票列表缺code列,契约不符')
                stock_list = stock_list['code'].astype(str).tolist()

            # 根据策略类型选择筛选方法
            if strategy_type == "技术指标筛选":
                results = self.screen_by_technical(
                    stock_list, technical_params, as_of=as_of)
            elif strategy_type == "基本面筛选":
                results = self.screen_by_fundamental(
                    stock_list, fundamental_params, as_of=as_of)
            elif strategy_type == "资金流向筛选":
                results = self.screen_by_capital(stock_list, capital_params, as_of=as_of)
            elif strategy_type in ("综合筛选", "综合", None, ""):
                results = self.screen_by_all(stock_list,
                                             technical_params,
                                             fundamental_params,
                                             capital_params, as_of=as_of)
            else:
                raise ValueError(f'未知筛选策略: {strategy_type!r}')

            # 根据模板进一步筛选
            if template:
                results = self.apply_template(results, template)

            return results

        except ValueError:
            raise  # PIT拒绝不吞成空结果冒充无股票入选
        except Exception as e:
            logger.error(f"筛选股票失败: {str(e)}")
            return pd.DataFrame()

    def screen_by_technical(self, stock_list: List[str], params: Dict[str, Any], as_of=None) -> pd.DataFrame:
        """技术指标筛选，使用新的指标系统"""
        results = []

        # 获取所有可用指标
        try:
            indicators = get_all_indicators_metadata()
            category_map = {}
            for ind in indicators:
                cat = ind.get('category', '其他')
                if cat not in category_map:
                    category_map[cat] = []
                category_map[cat].append(ind['name'])

            visible_count = {cat: len(names)
                             for cat, names in category_map.items() if names}
            for cat, count in visible_count.items():
                logger.error(
                    f"筛选分类: {cat}，可见指标数: {count}")

            if not indicators:
                logger.warning(
                    "未检测到任何指标，请检查指标系统是否正确初始化！")
                logger.error("【错误】未检测到任何指标，请检查指标系统是否正确初始化！")
                return pd.DataFrame()
        except Exception as e:
            logger.info(f"获取指标元数据失败: {str(e)}")
            return pd.DataFrame()

        for stock in stock_list:
            try:
                kdata = self.data_manager.get_kdata(stock)
                if as_of is not None and not kdata.empty:
                    _cut = pd.Timestamp(as_of)
                    if 'date' in kdata.columns:
                        kdata = kdata[pd.to_datetime(kdata['date']) <= _cut]
                    elif isinstance(kdata.index, pd.DatetimeIndex):
                        kdata = kdata[kdata.index <= _cut]
                    else:
                        continue  # 无日期列无法截断,拒绝冒充截面
                if kdata.empty or len(kdata) < 30:
                    logger.info(
                        f"股票 {stock} K线数据为空或不足30根，跳过。")
                    continue
                _ok, _bar_date, _stale = self._freshness(kdata, params, as_of)
                if not _ok:
                    continue

                # 计算常用指标
                indicator_values = {}
                try:
                    # 计算MA
                    ma_result = calculate_indicator(
                        "MA", kdata, timeperiod=5)
                    indicator_values['MA'] = ma_result['MA']

                    # 计算EMA
                    ema_result = calculate_indicator(
                        "EMA", kdata, timeperiod=12)
                    indicator_values['EMA'] = ema_result['EMA']

                    # 计算MACD
                    macd_result = calculate_indicator("MACD", kdata)
                    indicator_values['MACD'] = macd_result['MACD']
                    indicator_values['MACD_SIGNAL'] = macd_result['MACDSignal']
                    indicator_values['MACD_HIST'] = macd_result['MACDHist']

                    # 计算RSI
                    rsi_result = calculate_indicator(
                        "RSI", kdata, timeperiod=14)
                    indicator_values['RSI'] = rsi_result['RSI']
                except Exception as e:
                    logger.warning(
                        f"股票 {stock} 指标计算失败: {str(e)}")
                    continue

                # 提取指标值
                ma_short = indicator_values.get('MA')
                ma_long = indicator_values.get('EMA')
                macd = indicator_values.get('MACD')
                rsi = indicator_values.get('RSI')

                def last_val(x):
                    if x is None:
                        return None
                    if isinstance(x, pd.Series):
                        _v = x.iloc[-1] if len(x) else None
                        return None if _v is None or pd.isna(_v) else _v  # 尾部NaN不取任意旧值
                    if isinstance(x, pd.DataFrame):
                        # 取第一个非空列的最后一个值
                        _v = x.iloc[-1, 0] if len(x) and len(x.columns) else None
                        return None if _v is None or pd.isna(_v) else _v
                    if isinstance(x, (list, np.ndarray)):
                        arr = np.array(x, dtype=float)
                        return arr[-1] if arr.size and not np.isnan(arr[-1]) else None
                    return x

                # 增加日志，便于排查
                logger.info(
                    f"股票 {stock} 指标取值: MA={last_val(ma_short)}, EMA={last_val(ma_long)}, MACD={last_val(macd)}, RSI={last_val(rsi)}")

                if all(x is not None for x in [ma_short, ma_long, macd, rsi]):
                    try:
                        ma_short_val = last_val(ma_short)
                        ma_long_val = last_val(ma_long)
                        macd_val = last_val(macd)
                        rsi_val = last_val(rsi)
                        if ma_short_val is None or ma_long_val is None or macd_val is None or rsi_val is None:
                            logger.warning(
                                f"股票 {stock} 指标有空值，跳过。")
                            continue
                        if ma_short_val > ma_long_val and macd_val > 0 and rsi_val > params.get('rsi_value', 50):
                            info = self.data_manager.get_stock_info(stock)
                            results.append({
                                'code': stock,
                                'name': info['name'],
                                'industry': info['industry'],
                                'price': kdata['close'].iloc[-1],
                                'change': (kdata['close'].iloc[-1] / kdata['close'].iloc[-2] - 1) * 100,
                                'pe': info['pe'],
                                'pb': info['pb'],
                                'roe': info['roe'],
                                'main_force': self.get_main_force(stock),
                                'north_money': self.get_north_money(stock),
                                'bar_date': _bar_date,
                                'stale_days': _stale
                            })
                    except Exception as e:
                        logger.warning(
                            f"股票 {stock} 指标筛选判断异常: {str(e)}")
                        continue
                else:
                    logger.warning(
                        f"股票 {stock} 指标缺失，未参与筛选。")
            except Exception as e:
                logger.warning(
                    f"处理股票 {stock} 失败: {str(e)}")
                continue
        return pd.DataFrame(results)

    def screen_by_fundamental(self,
                              stock_list: List[str],
                              params: Dict[str, Any], as_of=None) -> pd.DataFrame:
        """基本面筛选(当前快照,无PIT;as_of历史截面拒绝)

        Args:
            stock_list: 股票列表
            params: 基本面参数

        Returns:
            筛选结果DataFrame
        """
        if as_of is not None:
            raise ValueError('基本面筛选无PIT历史源,as_of截面拒绝(防前视)')
        results = []

        all_info = self.data_manager.get_stock_list()
        if all_info.empty:
            logger.warning("股票列表为空，无法进行基本面筛选")
            return pd.DataFrame()

        if 'code' in all_info.columns:
            all_info = all_info.set_index('code')

        qualified = all_info[
            (all_info['pe'] >= params['pe_min']) & (all_info['pe'] <= params['pe_max']) &
            (all_info['pb'] >= params['pb_min']) & (all_info['pb'] <= params['pb_max']) &
            (all_info['roe'] >= params['roe_min'])
        ]

        if stock_list is not None and len(stock_list) > 0:
            qualified_codes = [s for s in stock_list if s in qualified.index]
        else:
            qualified_codes = qualified.index.tolist()

        for code in qualified_codes:
            try:
                kdata = self.data_manager.get_kdata(code)
                _ok, _bar_date, _stale = self._freshness(kdata, params)
                if not _ok or len(kdata) < 2:
                    continue  # 旧K线价格不得冒充当前基本面截面
                info = qualified.loc[code].to_dict()
                results.append({
                    'code': code,
                    'name': info['name'],
                    'industry': info.get('industry', ''),
                    'price': kdata['close'].iloc[-1],
                    'change': (kdata['close'].iloc[-1] / kdata['close'].iloc[-2] - 1) * 100,
                    'pe': info['pe'],
                    'pb': info['pb'],
                    'roe': info['roe'],
                    'main_force': self.get_main_force(code),
                    'north_money': self.get_north_money(code),
                    'bar_date': _bar_date,
                    'stale_days': _stale
                })

            except Exception as e:
                logger.warning(
                    f"处理股票 {code} 失败: {str(e)}")
                continue

        return pd.DataFrame(results)

    def screen_by_capital(self,
                          stock_list: List[str],
                          params: Dict[str, Any], as_of=None) -> pd.DataFrame:
        """资金流向筛选(当前快照,无PIT;as_of历史截面拒绝)

        Args:
            stock_list: 股票列表
            params: 资金流向参数

        Returns:
            筛选结果DataFrame
        """
        if as_of is not None:
            raise ValueError('资金流向筛选无PIT历史源,as_of截面拒绝(防前视)')
        results = []

        for stock in stock_list:
            try:
                main_force = self.get_main_force(
                    stock, params['main_force_days'])
                north_money = self.get_north_money(stock, params['north_days'])

                if main_force is None or north_money is None:
                    continue  # 未知不冒充净流入0参与阈值
                if (main_force >= params['main_force_amount'] and
                        north_money >= params['north_amount']):
                    info = self.data_manager.get_stock_info(stock)
                    if not info:
                        continue
                    kdata = self.data_manager.get_kdata(stock)
                    _ok, _bar_date, _stale = self._freshness(kdata, params)
                    if not _ok or len(kdata) < 2:
                        continue
                    results.append({
                        'code': stock,
                        'name': info['name'],
                        'industry': info.get('industry', ''),
                        'price': kdata['close'].iloc[-1],
                        'change': (kdata['close'].iloc[-1] / kdata['close'].iloc[-2] - 1) * 100,
                        'pe': info.get('pe'),
                        'pb': info.get('pb'),
                        'roe': info.get('roe'),
                        'main_force': main_force,
                        'north_money': north_money,
                        'bar_date': _bar_date,
                        'stale_days': _stale
                    })

            except Exception as e:
                logger.warning(
                    f"处理股票 {stock} 失败: {str(e)}")
                continue

        return pd.DataFrame(results)

    def screen_by_all(self,
                      stock_list: List[str],
                      technical_params: Dict[str, Any],
                      fundamental_params: Dict[str, Any],
                      capital_params: Dict[str, Any], as_of=None) -> pd.DataFrame:
        """综合筛选(任一命中并集,非交集;语义待主人确认)

        Args:
            stock_list: 股票列表
            technical_params: 技术指标参数
            fundamental_params: 基本面参数
            capital_params: 资金流向参数

        Returns:
            筛选结果DataFrame
        """
        # 分别进行筛选
        technical_results = self.screen_by_technical(
            stock_list, technical_params, as_of=as_of)
        fundamental_results = self.screen_by_fundamental(
            stock_list, fundamental_params, as_of=as_of)
        capital_results = self.screen_by_capital(stock_list, capital_params, as_of=as_of)

        # 合并结果
        results = pd.concat(
            [technical_results, fundamental_results, capital_results])
        results = results.drop_duplicates(subset=['code'])

        return results

    def apply_template(self, results: pd.DataFrame, template: str) -> pd.DataFrame:
        """应用策略模板

        Args:
            results: 筛选结果
            template: 策略模板

        Returns:
            应用模板后的结果
        """
        if template == "强势股筛选":
            # 筛选涨幅大于5%的股票
            results = results[results['change'] > 5]
        elif template == "价值投资":
            # 筛选低市盈率、高ROE的股票
            results = results[(results['pe'] < 20) & (results['roe'] > 15)]
        elif template == "成长股筛选":
            # 筛选高ROE、高增长的股票
            results = results[(results['roe'] > 20) & (results['change'] > 0)]
        elif template == "反转策略":
            # 筛选超跌反弹的股票
            results = results[results['change'] < -5]
        elif template == "动量策略":
            # 筛选连续上涨的股票
            results = results[results['change'] > 0]
        else:
            raise ValueError(f"未知筛选模板: {template!r}")

        return results

    def check_ma_cross(self, ma_short: pd.Series, ma_long: pd.Series) -> bool:
        """检查均线金叉

        Args:
            ma_short: 短期均线
            ma_long: 长期均线

        Returns:
            是否金叉
        """
        if len(ma_short) < 2 or len(ma_long) < 2:
            return False

        return ma_short.iloc[-2] < ma_long.iloc[-2] and ma_short.iloc[-1] > ma_long.iloc[-1]

    def check_macd_signal(self, macd: pd.DataFrame, signal: str) -> bool:
        """检查MACD信号

        Args:
            macd: MACD指标
            signal: 信号类型

        Returns:
            是否符合信号
        """
        if len(macd) < 2:
            return False

        if signal not in ("金叉", "死叉", "多头", "空头"):
            logger.warning(f"未知MACD信号拒绝落入空头分支: {signal!r}")
            return False
        if signal == "金叉":
            return macd['DIF'].iloc[-2] < macd['DEA'].iloc[-2] and macd['DIF'].iloc[-1] > macd['DEA'].iloc[-1]
        elif signal == "死叉":
            return macd['DIF'].iloc[-2] > macd['DEA'].iloc[-2] and macd['DIF'].iloc[-1] < macd['DEA'].iloc[-1]
        elif signal == "多头":
            return macd['DIF'].iloc[-1] > 0 and macd['DEA'].iloc[-1] > 0
        else:  # 空头
            return macd['DIF'].iloc[-1] < 0 and macd['DEA'].iloc[-1] < 0

    def check_rsi_condition(self, rsi: pd.Series, operator: str, value: int) -> bool:
        """检查RSI条件

        Args:
            rsi: RSI指标
            operator: 比较运算符
            value: 比较值

        Returns:
            是否符合条件
        """
        if len(rsi) < 1:
            return False

        if operator not in (">", "<", ">=", "<=", "=="):
            logger.warning(f"未知RSI算子拒绝落入<=分支: {operator!r}")
            return False
        if operator == ">":
            return rsi.iloc[-1] > value
        elif operator == "<":
            return rsi.iloc[-1] < value
        elif operator == ">=":
            return rsi.iloc[-1] >= value
        elif operator == "==":
            return rsi.iloc[-1] == value
        else:  # "<="
            return rsi.iloc[-1] <= value

    def get_main_force(self, stock: str, days: int = 5):  # None=未知,不编0
        """获取主力资金净流入

        Args:
            stock: 股票代码
            days: 天数

        Returns:
            净流入金额(万)
        """
        try:
            # 获取资金流向数据
            if isinstance(days, bool) or not isinstance(days, int) or not (1 <= days <= 365):
                logger.warning(f"days须1..365整数: {days!r}"); return None
            capital_flow = self.data_manager.get_capital_flow(stock)
            if capital_flow is None or capital_flow.empty or 'main_force' not in capital_flow:
                return None
            _win = capital_flow['main_force'].tail(days)
            if len(_win) < days:
                return None  # 窗口不完整不冒充days天合计
            import numpy as _np
            _vals = _win.to_numpy(dtype=float) if not _win.dtype == bool else None
            if _vals is None or not _np.isfinite(_vals).all():
                return None  # NaN部分和不披露即假合计
            return float(_vals.sum())

        except Exception as e:
            logger.warning(f"获取主力资金失败: {str(e)}")
            return None

    def get_north_money(self, stock: str, days: int = 5):  # None=未知,不编0
        """获取北向资金净流入

        Args:
            stock: 股票代码
            days: 天数

        Returns:
            净流入金额(万)
        """
        try:
            # 获取北向资金数据
            if isinstance(days, bool) or not isinstance(days, int) or not (1 <= days <= 365):
                logger.warning(f"days须1..365整数: {days!r}"); return None
            north_money = self.data_manager.get_north_money(stock)
            if north_money is None or north_money.empty or 'amount' not in north_money:
                return None
            _win = north_money['amount'].tail(days)
            if len(_win) < days:
                return None
            import numpy as _np
            _vals = _win.to_numpy(dtype=float) if not _win.dtype == bool else None
            if _vals is None or not _np.isfinite(_vals).all():
                return None
            return float(_vals.sum())

        except Exception as e:
            logger.warning(f"获取北向资金失败: {str(e)}")
            return None

    @staticmethod
    def _template_path(template_name):
        """模板名围栏:拒绝路径分隔/穿越,返回目录内路径或None。"""
        import re as _re
        if not isinstance(template_name, str) or not _re.fullmatch(r'[\w\-\u4e00-\u9fff]{1,64}', template_name.strip()):
            return None
        _dir = os.path.realpath("templates/stock_screener")
        _path = os.path.realpath(os.path.join(_dir, f"{template_name.strip()}.json"))
        return _path if os.path.dirname(_path) == _dir else None

    def save_strategy(self, strategy_type: str, conditions: dict, template_name: str = None) -> bool:
        """保存选股策略

        Args:
            strategy_type: 策略类型
            conditions: 选股条件
            template_name: 模板名称，如果为None则使用默认名称
        """
        try:
            if template_name is None:
                template_name = f"{strategy_type}_{datetime.now().strftime('%Y%m%d_%H%M%S')}"

            template = {
                "strategy_type": strategy_type,
                "conditions": conditions,
                "create_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            }

            template_path = self._template_path(template_name)
            if template_path is None:
                logger.error(f"模板名非法拒绝路径穿越: {template_name!r}")
                return False
            os.makedirs(os.path.dirname(template_path), exist_ok=True)
            _tmp = template_path + f".tmp{os.getpid()}"
            with open(_tmp, "w", encoding="utf-8") as f:
                json.dump(template, f, ensure_ascii=False, indent=4)
            os.replace(_tmp, template_path)
            logger.info(f"策略模板已保存: {template_name}")
            return True
        except Exception as e:
            logger.error(f"保存策略模板失败: {str(e)}")
            return False

    def load_strategy(self, template_name: str) -> tuple:
        """加载选股策略模板

        Args:
            template_name: 模板名称

        Returns:
            (strategy_type, conditions): 策略类型和条件
        """
        try:
            template_path = self._template_path(template_name)
            if template_path is None:
                raise ValueError(f"模板名非法: {template_name!r}")
            if not os.path.exists(template_path):
                raise FileNotFoundError(f"模板文件不存在: {template_name}")

            with open(template_path, "r", encoding="utf-8") as f:
                template = json.load(f)

            return template["strategy_type"], template["conditions"]

        except Exception as e:
            logger.error(f"加载策略模板失败: {str(e)}")
            return None, None

    def list_templates(self) -> list:
        """获取所有策略模板列表

        Returns:
            list: 模板名称列表
        """
        try:
            template_dir = "templates/stock_screener"
            if not os.path.exists(template_dir):
                return []

            templates = []
            for filename in os.listdir(template_dir):
                if filename.endswith(".json"):
                    template_name = os.path.splitext(filename)[0]
                    templates.append(template_name)

            return sorted(templates)

        except Exception as e:
            logger.error(f"获取策略模板列表失败: {str(e)}")
            return []

    def delete_template(self, template_name: str) -> bool:
        """删除策略模板

        Args:
            template_name: 模板名称
        """
        try:
            template_path = self._template_path(template_name)
            if template_path is None:
                logger.error(f"模板名非法拒绝删除: {template_name!r}")
                return False
            if os.path.exists(template_path):
                os.remove(template_path)
                logger.info(f"策略模板已删除: {template_name}")
                return True
            return False
        except Exception as e:
            logger.error(f"删除策略模板失败: {str(e)}")
            return False

    def get_indicator_categories(self):
        """获取指标分类"""
        try:
            return get_indicator_categories()
        except Exception as e:
            logger.error(f"获取指标分类失败: {str(e)}")
            return {
                "趋势指标": ["MA", "EMA", "MACD"],
                "震荡指标": ["RSI", "KDJ", "CCI"],
                "成交量指标": ["OBV", "VOLUME"],
                "波动率指标": ["ATR", "BOLL"]
            }
