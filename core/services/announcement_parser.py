"""
公告解析引擎

智能解析公司公告，提供自动分类、关键信息提取、重要性评级等功能。
支持多种公告类型的智能识别和结构化处理。

作者: FactorWeave-Quant增强团队
版本: 1.0
日期: 2025-09-21
"""

import re
import json
from datetime import datetime
from typing import Dict, List, Optional, Any, Tuple
from dataclasses import dataclass, field
import pandas as pd

from loguru import logger

# 尝试导入jieba，如果失败则使用简单的分词替代
try:
    import jieba
    JIEBA_AVAILABLE = True
except ImportError:
    logger.warning("jieba模块不可用，将使用简单分词功能")
    JIEBA_AVAILABLE = False

    # 创建jieba的简单替代
    class SimpleJieba:
        @staticmethod
        def initialize():
            pass

        @staticmethod
        def cut(text):
            # 简单的中文分词替代：按标点符号和空格分割
            import re
            return re.findall(r'[\w\u4e00-\u9fff]+', text)

    jieba = SimpleJieba()

logger = logger.bind(module=__name__)


@dataclass
class ParsedAnnouncement:
    """解析后的公告数据"""
    original_title: str
    original_content: str

    # 分类结果
    category: str  # 主分类
    subcategory: str  # 子分类
    confidence_score: float  # 分类置信度

    # 关键信息提取
    key_metrics: Dict[str, Any] = field(default_factory=dict)
    key_dates: List[datetime] = field(default_factory=list)
    key_amounts: List[float] = field(default_factory=list)
    key_percentages: List[float] = field(default_factory=list)

    # 情绪分析
    sentiment_score: float = None  # -1到1,None=未评估不冒充中性
    sentiment_label: str = "未知"  # 正面/负面/中性/未知

    # 重要性评级
    importance_level: Optional[int] = None  # 1-5级;None=未评估(失败占位不冒充最高/中等)
    impact_assessment: str = ""

    # 实体识别
    mentioned_companies: List[str] = field(default_factory=list)
    mentioned_products: List[str] = field(default_factory=list)
    mentioned_regions: List[str] = field(default_factory=list)

    # iter178: 批量身份/逐项回执,失败不静默错位
    source_id: Any = None
    source_symbol: Any = None
    parse_error: str = None
    degraded: bool = False  # 重复source_id等降级披露,不冒充完整成功
    duplicate_source_id: bool = False
    degraded_reasons: List[str] = field(default_factory=list)  # iter224B 越界/远期披露
    confidence_calibrated: bool = False  # 份额分未校准,不得当概率

    # 元数据
    parse_time: datetime = field(default_factory=datetime.now)
    parser_version: str = "1.0"


class AnnouncementParser:
    """
    公告解析引擎

    提供智能公告分类、关键信息提取、重要性评级等功能。
    支持多种公告类型的自动识别和结构化处理。
    """

    def __init__(self):
        # 公告分类规则
        self.category_rules = {
            '业绩相关': {
                'keywords': ['业绩预告', '业绩快报', '年报', '季报', '半年报', '净利润', '营业收入', '盈利'],
                'patterns': [
                    r'净利润.*?(-?[\d,]+\.?\d*(?:万亿|千亿|千万|亿|万|千|百|十)?)元',
                    r'营业收入.*?(-?[\d,]+\.?\d*(?:万亿|千亿|千万|亿|万|千|百|十)?)元',
                    r'同比.*?增长.*?(\d+\.?\d*)%',
                    r'预计.*?净利润.*?(-?[\d,]+\.?\d*(?:万亿|千亿|千万|亿|万|千|百|十)?)元'
                ],
                'importance_base': 4
            },
            '重大事项': {
                'keywords': ['重大资产重组', '收购', '兼并', '投资', '合作协议', '战略合作', '重大合同'],
                'patterns': [
                    r'投资.*?(-?[\d,]+\.?\d*(?:万亿|千亿|千万|亿|万|千|百|十)?)元',
                    r'收购.*?(\d+\.?\d*)%.*?股权',
                    r'合同金额.*?(-?[\d,]+\.?\d*(?:万亿|千亿|千万|亿|万|千|百|十)?)元'
                ],
                'importance_base': 4
            },
            '股权变动': {
                'keywords': ['股权转让', '增持', '减持', '股东', '控股', '股份变动'],
                'patterns': [
                    r'增持.*?(-?[\d,]+\.?\d*(?:万|千|百|十)?)股',
                    r'减持.*?(-?[\d,]+\.?\d*(?:万|千|百|十)?)股',
                    r'持股比例.*?(\d+\.?\d*)%'
                ],
                'importance_base': 3
            },
            '分红派息': {
                'keywords': ['分红', '派息', '股息', '红利', '现金分红', '股票股利'],
                'patterns': [
                    r'每10股.*?派.*?(\d+\.?\d*)元',
                    r'股息率.*?(\d+\.?\d*)%',
                    r'分红.*?(-?[\d,]+\.?\d*(?:万亿|千亿|千万|亿|万|千|百|十)?)元'
                ],
                'importance_base': 2
            },
            '风险提示': {
                'keywords': ['风险提示', '诉讼', '仲裁', '处罚', '调查', '违规', '停牌'],
                'patterns': [
                    r'诉讼.*?金额.*?(-?[\d,]+\.?\d*(?:万亿|千亿|千万|亿|万|千|百|十)?)元',
                    r'罚款.*?(\d+\.?\d*)[万千百十]?元'
                ],
                'importance_base': 4
            },
            '人事变动': {
                'keywords': ['董事', '监事', '高管', '总经理', '董事长', '辞职', '任命'],
                'patterns': [
                    r'(董事长|总经理|副总经理|财务总监|董事会秘书).*?(辞职|任命|变更)'
                ],
                'importance_base': 2
            },
            '其他公告': {
                'keywords': ['澄清', '说明', '提示性公告', '补充公告'],
                'patterns': [],
                'importance_base': 1
            }
        }

        # 情绪词典
        self.positive_words = {
            '增长', '上升', '提高', '改善', '优化', '成功', '突破', '创新', '领先', '优秀',
            '盈利', '收益', '利润', '营收', '业绩', '发展', '扩张', '合作', '签约', '中标'
        }

        self.negative_words = {
            '下降', '减少', '亏损', '损失', '风险', '问题', '困难', '挑战', '诉讼', '处罚',
            '违规', '停牌', '延期', '取消', '终止', '失败', '下滑', '恶化', '减持', '辞职'
        }

        # 数值提取模式
        self.amount_patterns = [
            r'(-?[\d,]+\.?\d*(?:万亿|千亿|千万|亿|万|千|百|十)?)元',
            r'(-?[\d,]+\.?\d*(?:万亿|千亿|千万|亿|万|千|百|十)?)股',
            r'(\d+\.?\d*)%',
            r'(\d{4})[年]?(\d{1,2})[月]?(\d{1,2})?[日]?'
        ]

        # 初始化分词器
        jieba.initialize()

        logger.info("公告解析引擎初始化完成")

    def parse_announcement(self, title: str, content: str) -> ParsedAnnouncement:
        """
        解析公告

        Args:
            title: 公告标题
            content: 公告内容

        Returns:
            ParsedAnnouncement: 解析结果
        """
        try:
            if not isinstance(title,str) or not isinstance(content,str):
                raise TypeError('title/content须字符串')
            if len(content)>200000 or len(title)>10000:
                raise ValueError('公告文本超上限拒绝正则放大')
            logger.debug(f"开始解析公告: {title[:50]}...")

            # 1. 公告分类
            category, subcategory, confidence = self._classify_announcement(title, content)

            # 2. 关键信息提取
            key_metrics = self._extract_key_metrics(title, content, category)
            key_dates, _date_reasons = self._extract_dates_with_flags(content)
            key_amounts = self._extract_amounts(content)
            key_percentages, _pct_reasons = self._extract_percentages_with_flags(content)
            _degraded_reasons = _date_reasons + _pct_reasons
            if any(str(k).endswith('_越界') for k in key_metrics):
                _degraded_reasons.append('关键指标百分比越界')

            # 3. 情绪分析
            sentiment_score, sentiment_label = self._analyze_sentiment(title, content)

            # 4. 重要性评级
            importance_level, impact_assessment = self._assess_importance(
                title, content, category, key_metrics
            )

            # 5. 实体识别
            mentioned_companies = self._extract_companies(content)
            mentioned_products = self._extract_products(content)
            mentioned_regions = self._extract_regions(content)

            # 构建解析结果
            parsed = ParsedAnnouncement(
                original_title=title,
                original_content=content,
                category=category,
                subcategory=subcategory,
                confidence_score=confidence,
                key_metrics=key_metrics,
                key_dates=key_dates,
                key_amounts=key_amounts,
                key_percentages=key_percentages,
                sentiment_score=sentiment_score,
                sentiment_label=sentiment_label,
                importance_level=importance_level,
                impact_assessment=impact_assessment,
                mentioned_companies=mentioned_companies,
                mentioned_products=mentioned_products,
                mentioned_regions=mentioned_regions,
                degraded=bool(_degraded_reasons),
                degraded_reasons=_degraded_reasons
            )

            logger.info(f"公告解析完成: 分类={category}, 重要性={importance_level}, 情绪={sentiment_label}")
            return parsed

        except Exception as e:
            logger.error(f"公告解析失败: {e}")
            # 返回基础解析结果
            return ParsedAnnouncement(
                original_title=title if isinstance(title,str) else '',
                original_content=content if isinstance(content,str) else '',
                category="其他公告",
                subcategory="",
                confidence_score=0.0,  # 解析失败不编造0.5
                parse_error=f'{type(e).__name__}: {e}'
            )

    def _classify_announcement(self, title: str, content: str) -> Tuple[str, str, float]:
        """公告分类"""
        try:
            text = title + " " + content
            text = text.lower()

            category_scores = {}

            # 基于关键词匹配计算分数
            for category, rules in self.category_rules.items():
                score = 0

                # 关键词匹配
                for keyword in rules['keywords']:
                    if keyword in text:
                        score += 1

                # 模式匹配
                for pattern in rules['patterns']:
                    matches = re.findall(pattern, text)
                    score += len(matches) * 2  # 模式匹配权重更高

                if score > 0:
                    category_scores[category] = score

            if not category_scores:
                return "其他公告", "", 0.0  # 未知分类置信0,不编0.5

            # 选择得分最高的分类
            best_category = max(category_scores, key=category_scores.get)
            max_score = category_scores[best_category]

            # 计算置信度
            total_score = sum(category_scores.values())
            # iter178: 单关键词份额1.0冒充置信;按证据量封顶,仍未校准
            confidence = (max_score / total_score if total_score > 0 else 0.0) * min(1.0, max_score/5.0)

            # 子分类（简化处理）
            subcategory = self._get_subcategory(best_category, title, content)

            return best_category, subcategory, confidence

        except Exception as e:
            logger.error(f"公告分类失败: {e}")
            return "其他公告", "", 0.0  # 未知分类置信0,不编0.5

    def _get_subcategory(self, category: str, title: str, content: str) -> str:
        """获取子分类"""
        try:
            if category == "业绩相关":
                if "预告" in title:
                    return "业绩预告"
                elif "快报" in title:
                    return "业绩快报"
                elif "年报" in title:
                    return "年度报告"
                elif "季报" in title or "三季" in title:
                    return "季度报告"
                else:
                    return "业绩公告"

            elif category == "重大事项":
                if "收购" in title or "并购" in title:
                    return "收购兼并"
                elif "投资" in title:
                    return "对外投资"
                elif "合作" in title:
                    return "战略合作"
                else:
                    return "重大事项"

            elif category == "股权变动":
                if "增持" in title:
                    return "股东增持"
                elif "减持" in title:
                    return "股东减持"
                else:
                    return "股权变动"

            return ""

        except Exception as e:
            logger.error(f"获取子分类失败: {e}")
            return ""

    def _extract_key_metrics(self, title: str, content: str, category: str) -> Dict[str, Any]:
        """提取关键指标"""
        try:
            metrics = {}
            text = title + " " + content

            if category == "业绩相关":
                # 提取业绩相关指标

                # 净利润
                # iter178: 亏损符号不得丢;上年同期不冒充本期
                _np=None
                for _m in re.finditer(r'(上年同期|去年同期|上期|本期|报告期)?[^。；;]{0,12}?净利润\s*(亏损|为负|负)?\s*(-?[\d,]+\.?\d*(?:万亿|千亿|千万|亿|万|千|百|十)?)元', text):
                    if _m.group(1) in ('上年同期','去年同期','上期'):
                        continue
                    _v=self._convert_amount(_m.group(3))
                    if _v is None: continue
                    if _m.group(2): _v=-abs(_v)
                    _np=_v; break
                if _np is not None:
                    metrics['净利润'] = _np

                # 营业收入
                revenue_pattern = r'营业收入.*?(-?[\d,]+\.?\d*(?:万亿|千亿|千万|亿|万|千|百|十)?)元'
                matches = re.findall(revenue_pattern, text)
                if matches:
                    _v = self._convert_amount(matches[0])
                    if _v is not None:
                        metrics['营业收入'] = _v

                # 同比增长率
                _gm=re.search(r'同比.*?(增长|上升|下降|减少|下滑)?[^。；;]{0,8}?([+-]?\d+\.?\d*)%', text)
                if _gm and (_gm.group(1) or _gm.group(2).startswith(('+', '-'))):
                    _gv=float(_gm.group(2))
                    if _gm.group(2).startswith(('+', '-')):
                        metrics['同比增长率'] = _gv  # 显式符号优先,不被方向词翻转
                    else:
                        metrics['同比增长率'] = -_gv if _gm.group(1) in ('下降','减少','下滑') else _gv

            elif category == "重大事项":
                # 提取投资金额
                investment_pattern = r'投资.*?(-?[\d,]+\.?\d*(?:万亿|千亿|千万|亿|万|千|百|十)?)元'
                matches = re.findall(investment_pattern, text)
                if matches:
                    _v = self._convert_amount(matches[0])
                    if _v is not None:
                        metrics['投资金额'] = _v

                # 合同金额
                contract_pattern = r'合同金额.*?(-?[\d,]+\.?\d*(?:万亿|千亿|千万|亿|万|千|百|十)?)元'
                matches = re.findall(contract_pattern, text)
                if matches:
                    _v = self._convert_amount(matches[0])
                    if _v is not None:
                        metrics['合同金额'] = _v

            elif category == "股权变动":
                # 持股比例
                holding_pattern = r'持股比例.*?(\d+\.?\d*)%'
                matches = re.findall(holding_pattern, text)
                if matches:
                    _hv=float(matches[0])
                    if 0<=_hv<=100:
                        metrics['持股比例'] = _hv
                    else:
                        metrics['持股比例_越界'] = _hv  # iter178 不原样接受

                # 变动股数
                shares_pattern = r'(增持|减持).*?(-?[\d,]+\.?\d*(?:万|千|百|十)?)股'
                matches = re.findall(shares_pattern, text)
                if matches:
                    action, amount = matches[0]
                    metrics['变动类型'] = action
                    _v = self._convert_amount(amount)
                    if _v is not None:
                        metrics['变动股数'] = _v

            elif category == "分红派息":
                # 分红方案
                dividend_pattern = r'每10股.*?派.*?(\d+\.?\d*)元'
                matches = re.findall(dividend_pattern, text)
                if matches:
                    metrics['每10股派息'] = float(matches[0])

                # 股息率
                yield_pattern = r'股息率.*?(\d+\.?\d*)%'
                matches = re.findall(yield_pattern, text)
                if matches:
                    metrics['股息率'] = float(matches[0])

            return metrics

        except Exception as e:
            logger.error(f"提取关键指标失败: {e}")
            return {}

    def _extract_dates(self, content: str) -> List[datetime]:
        return self._extract_dates_with_flags(content)[0]

    def _extract_dates_with_flags(self, content: str):
        """提取日期(iter224B):远未来/过古/非法日期排除并记degraded。

        上限今日+20年(债券到期/锁定期等远期安排合法,2099类垃圾拒绝),
        下限1900年。
        """
        from datetime import timedelta as _td
        dates, reasons = [], []
        _max_date = datetime.now() + _td(days=20 * 366)
        _min_date = datetime(1900, 1, 1)
        date_patterns = [
            r'(\d{4})年(\d{1,2})月(\d{1,2})日',
            r'(\d{4})-(\d{1,2})-(\d{1,2})',
            r'(\d{4})\.(\d{1,2})\.(\d{1,2})'
        ]
        for pattern in date_patterns:
            for match in re.findall(pattern, content):
                try:
                    year, month, day = map(int, match)
                    date = datetime(year, month, day)
                except ValueError:
                    reasons.append(f'非法日期排除: {match}')
                    continue
                if date > _max_date or date < _min_date:
                    reasons.append(f'日期超出合理范围排除: {date.date()}')
                    continue
                if date not in dates:
                    dates.append(date)
        return sorted(dates), reasons

    def _extract_amounts(self, content: str) -> List[float]:
        """提取金额"""
        try:
            amounts = []

            # 金额模式
            amount_pattern = r'(-?[\d,]+\.?\d*(?:万亿|千亿|千万|亿|万|千|百|十)?)元'
            matches = re.findall(amount_pattern, content)

            for match in matches:
                amount = self._convert_amount(match)
                if amount is not None and amount != 0:
                    amounts.append(amount)

            return sorted(set(amounts), reverse=True)  # 去重并按金额降序排列

        except Exception as e:
            logger.error(f"提取金额失败: {e}")
            return []

    def _extract_percentages(self, content: str) -> List[float]:
        return self._extract_percentages_with_flags(content)[0]

    def _extract_percentages_with_flags(self, content: str):
        """提取百分比(iter224B):显式负号/下降上下文符号不丢;

        >100%保留(增长率可超100)但记degraded披露,不静默丢弃;
        abs>10000视为垃圾排除并记degraded。下降至X%是水平值不取负。
        """
        percentages, reasons = [], []
        for m in re.finditer(r'([+\-−]?)(\d+(?:\.\d+)?)\s*%', content):
            try:
                value = float(m.group(2))
            except ValueError:
                continue
            sign = m.group(1)
            if sign in ('-', '−'):
                value = -value
            elif not sign:
                _ctx = content[max(0, m.start() - 16):m.start()]
                if re.search(r'(下降|减少|下滑|负增长)(了|幅度)?\s*$', _ctx) \
                        or re.search(r'(下降|减少|下滑)[^。；;至为]{0,6}$', _ctx):
                    value = -value
            if abs(value) > 10000:
                reasons.append(f'百分比越界排除: {value}%')
                continue
            if abs(value) > 100:
                reasons.append(f'百分比超过100%保留并披露: {value}%')
            percentages.append(value)
        return sorted(set(percentages), reverse=True), reasons

    def _analyze_sentiment(self, title: str, content: str) -> Tuple[float, str]:
        """情绪分析"""
        try:
            text = title + " " + content
            words = list(jieba.cut(text))

            positive_count = sum(1 for word in words if word in self.positive_words)
            negative_count = sum(1 for word in words if word in self.negative_words)

            total_sentiment_words = positive_count + negative_count

            if total_sentiment_words == 0:
                return None, "未知"  # 无情绪词证据不报中性0.0

            # 计算情绪分数
            sentiment_score = (positive_count - negative_count) / total_sentiment_words

            # 确定情绪标签
            if sentiment_score > 0.2:
                sentiment_label = "正面"
            elif sentiment_score < -0.2:
                sentiment_label = "负面"
            else:
                sentiment_label = "中性"

            return sentiment_score, sentiment_label

        except Exception as e:
            logger.error(f"情绪分析失败: {e}")
            return None, "未知"  # 异常不编中性

    def _assess_importance(self, title: str, content: str, category: str,
                           key_metrics: Dict[str, Any]) -> Tuple[int, str]:
        """重要性评级"""
        try:
            # 基础重要性分数
            base_score = self.category_rules.get(category, {}).get('importance_base', 3)

            # 根据关键指标调整重要性
            adjustment = 0

            if category == "业绩相关":
                # 业绩变化幅度影响重要性
                if '同比增长率' in key_metrics:
                    growth_rate = abs(key_metrics['同比增长率'])
                    if growth_rate > 50:
                        adjustment += 1
                    elif growth_rate > 20:
                        adjustment += 0.5

                # 净利润规模影响重要性
                if '净利润' in key_metrics:
                    net_profit = key_metrics['净利润']
                    if net_profit > 1000000000:  # 10亿以上
                        adjustment += 1
                    elif net_profit > 100000000:  # 1亿以上
                        adjustment += 0.5

            elif category == "重大事项":
                # 投资金额影响重要性
                if '投资金额' in key_metrics:
                    investment = key_metrics['投资金额']
                    if investment > 1000000000:  # 10亿以上
                        adjustment += 1
                    elif investment > 100000000:  # 1亿以上
                        adjustment += 0.5

            elif category == "风险提示":
                # 风险类公告默认重要性较高
                adjustment += 1

            # 标题关键词影响重要性
            high_importance_keywords = ['重大', '紧急', '重要', '特别', '临时']
            for keyword in high_importance_keywords:
                if keyword in title:
                    adjustment += 0.5
                    break

            # 计算最终重要性等级
            final_score = base_score + adjustment
            importance_level = max(1, min(5, int(round(final_score))))

            # 生成影响评估
            impact_assessment = self._generate_impact_assessment(
                category, importance_level, key_metrics
            )

            return importance_level, impact_assessment

        except Exception as e:
            logger.error(f"重要性评级失败: {e}")
            return 5, "未知影响(评级失败按最高)"

    def _generate_impact_assessment(self, category: str, importance_level: int,
                                    key_metrics: Dict[str, Any]) -> str:
        """生成影响评估"""
        try:
            if importance_level >= 4:
                impact_prefix = "重大影响"
            elif importance_level >= 3:
                impact_prefix = "中等影响"
            else:
                impact_prefix = "轻微影响"

            if category == "业绩相关":
                if '同比增长率' in key_metrics:
                    growth = key_metrics['同比增长率']
                    if growth > 0:
                        return f"{impact_prefix}：业绩增长{growth:.1f}%，对股价可能产生正面影响"
                    else:
                        return f"{impact_prefix}：业绩下滑{abs(growth):.1f}%，对股价可能产生负面影响"
                else:
                    return f"{impact_prefix}：业绩公告发布，需关注具体数据"

            elif category == "重大事项":
                if '投资金额' in key_metrics:
                    amount = key_metrics['投资金额']
                    return f"{impact_prefix}：重大投资{amount/100000000:.1f}亿元，影响公司未来发展"
                else:
                    return f"{impact_prefix}：重大事项公告，需关注具体内容"

            elif category == "股权变动":
                if '持股比例' in key_metrics:
                    ratio = key_metrics['持股比例']
                    return f"{impact_prefix}：股权变动至{ratio:.2f}%，可能影响公司治理结构"
                else:
                    return f"{impact_prefix}：股权结构发生变化"

            elif category == "风险提示":
                return f"{impact_prefix}：存在风险因素，投资者需谨慎关注"

            else:
                return f"{impact_prefix}：{category}类公告"

        except Exception as e:
            logger.error(f"生成影响评估失败: {e}")
            return "需要进一步分析"

    def _extract_companies(self, content: str) -> List[str]:
        """提取提及的公司"""
        try:
            companies = []

            # 公司名称模式
            company_patterns = [
                r'([A-Z]{2,}[a-z]*(?:\s+[A-Z][a-z]*)*(?:\s+(?:Inc|Corp|Ltd|Co|Group|Holdings)\.?))',
                r'([\u4e00-\u9fa5]+(?:股份)?(?:有限)?公司)',
                r'([\u4e00-\u9fa5]+集团)',
                r'([\u4e00-\u9fa5]+银行)',
                r'([\u4e00-\u9fa5]+保险)'
            ]

            for pattern in company_patterns:
                matches = re.findall(pattern, content)
                companies.extend(matches)

            # 去重并过滤
            companies = list(set(companies))
            companies = [c for c in companies if len(c) > 2 and len(c) < 50]

            return companies[:10]  # 最多返回10个

        except Exception as e:
            logger.error(f"提取公司名称失败: {e}")
            return []

    def _extract_products(self, content: str) -> List[str]:
        """提取提及的产品"""
        try:
            products = []

            # 产品关键词
            product_keywords = [
                '产品', '服务', '技术', '平台', '系统', '软件', '设备', '装置',
                '药品', '疫苗', '器械', '芯片', '电池', '材料', '化工', '钢铁'
            ]

            # 简单的产品提取（基于关键词前后的词汇）
            for keyword in product_keywords:
                pattern = f'([\\u4e00-\\u9fa5]{{2,8}}){keyword}'
                matches = re.findall(pattern, content)
                products.extend([m + keyword for m in matches])

            # 去重并过滤
            products = list(set(products))
            products = [p for p in products if len(p) > 2 and len(p) < 20]

            return products[:5]  # 最多返回5个

        except Exception as e:
            logger.error(f"提取产品名称失败: {e}")
            return []

    def _extract_regions(self, content: str) -> List[str]:
        """提取提及的地区"""
        try:
            regions = []

            # 地区模式
            region_patterns = [
                r'(北京|上海|广州|深圳|杭州|南京|苏州|成都|重庆|天津|武汉|西安|青岛|大连|厦门)',
                r'([\u4e00-\u9fa5]{2,4}省)',
                r'([\u4e00-\u9fa5]{2,4}市)',
                r'([\u4e00-\u9fa5]{2,4}区)',
                r'(美国|欧洲|日本|韩国|新加坡|香港|台湾|澳门)'
            ]

            for pattern in region_patterns:
                matches = re.findall(pattern, content)
                regions.extend(matches)

            # 去重
            regions = list(set(regions))

            return regions[:5]  # 最多返回5个

        except Exception as e:
            logger.error(f"提取地区名称失败: {e}")
            return []

    def _convert_amount(self, amount_str: str):
        """转换金额字符串为数值;解析失败返回None未知,不报0元。

        单位必须在捕获组内传入(旧正则把万/亿放在组外,金额被低估万倍);
        符号与千分位保留(亏损负净利润不得变正)。
        """
        try:
            if amount_str is None:
                return None
            text = str(amount_str).strip().replace(',', '').replace('，', '')
            m = re.fullmatch(r'(-?\d+\.?\d*)(万亿|千亿|千万|亿|万|千|百|十)?', text)
            if not m:
                return None
            amount = float(m.group(1))
            mult = {'万亿': 1e12, '千亿': 1e11, '千万': 1e7, '亿': 1e8,
                    '万': 1e4, '千': 1e3, '百': 1e2, '十': 1e1}.get(m.group(2), 1.0)
            return amount * mult
        except Exception as e:
            logger.error(f"转换金额失败: {amount_str}, {e}")
            return None

    def batch_parse_announcements(self, announcements: List[Dict[str, str]]) -> List[ParsedAnnouncement]:
        """批量解析:输入非法/超限抛错不返裸[];逐项失败占位importance=None。"""
        if isinstance(announcements, (str, bytes)) or not isinstance(announcements, (list, tuple)):
            raise TypeError('announcements须列表')
        if len(announcements) > 10000:
            raise ValueError('announcements超上限10000')
        logger.info(f"开始批量解析公告: {len(announcements)}条")
        parsed_results = []
        _seen_source_ids = set()
        for i, announcement in enumerate(announcements):
            try:
                if not isinstance(announcement, dict):
                    raise TypeError('公告条目须dict')
                # 身份别名互核:symbol/stock_code/code/ts_code冲突,
                # id/source_id/announcement_id冲突标parse_error
                _sym_aliases = [announcement[k] for k in
                                ('symbol', 'stock_code', 'code', 'ts_code')
                                if announcement.get(k) is not None]
                _id_aliases = [announcement[k] for k in
                               ('id', 'source_id', 'announcement_id')
                               if announcement.get(k) is not None]
                _identity_error = None
                if _sym_aliases:
                    from core.symbol_identity import identity_conflict
                    if identity_conflict(_sym_aliases):
                        _identity_error = f'身份别名冲突: {_sym_aliases!r}'
                if len(_id_aliases) > 1 and len(
                        {str(v).strip() for v in _id_aliases}) > 1:
                    _identity_error = f'source_id别名冲突: {_id_aliases!r}'
                if any(isinstance(v, bool) for v in _id_aliases):
                    _identity_error = f'source_id身份非法: {_id_aliases!r}'
                parsed = self.parse_announcement(
                    announcement.get('title', ''), announcement.get('content', ''))
                parsed.source_id = _id_aliases[0] if _id_aliases else i
                parsed.source_symbol = _sym_aliases[0] if _sym_aliases else None
                if _identity_error:
                    parsed.parse_error = (
                        f'{parsed.parse_error}; {_identity_error}'
                        if parsed.parse_error else _identity_error)
                    parsed.degraded = True
                # 重复source_id(显式)标degraded,后续重复项不冒充独立公告
                if _id_aliases:
                    _sid_key = str(parsed.source_id).strip()
                    if _sid_key in _seen_source_ids:
                        parsed.degraded = True
                        parsed.duplicate_source_id = True
                    else:
                        _seen_source_ids.add(_sid_key)
                parsed_results.append(parsed)
                if (i + 1) % 10 == 0:
                    logger.info(f"批量解析进度: {i + 1}/{len(announcements)}")
            except Exception as e:
                logger.error(f"解析第{i+1}条公告失败: {e}")
                _fail = ParsedAnnouncement(
                    original_title='', original_content='', category='其他公告',
                    subcategory='', confidence_score=0.0, importance_level=None,
                    parse_error=f'{type(e).__name__}: {e}', degraded=True)
                _fail.source_id = announcement.get('id', i) if isinstance(announcement, dict) else i
                _fail.source_symbol = announcement.get('symbol') if isinstance(announcement, dict) else None
                parsed_results.append(_fail)
        _ok = sum(1 for r in parsed_results if not getattr(r, 'parse_error', None))
        logger.info(f"批量解析完成: 成功{_ok}/{len(announcements)}条,失败{len(parsed_results)-_ok}条")
        return parsed_results

    def get_parsing_statistics(self, parsed_announcements: List[ParsedAnnouncement]) -> Dict[str, Any]:
        """解析统计:parse_error失败项排除出分布/均值并披露failed_count;
        空输入total=0/assessed=False,不返裸{}冒充。"""
        if parsed_announcements is None or isinstance(parsed_announcements, (str, bytes)) \
                or not isinstance(parsed_announcements, (list, tuple)):
            raise TypeError('parsed_announcements须列表')
        _all = list(parsed_announcements)
        _failed = [p for p in _all if getattr(p, 'parse_error', None)]
        _ok = [p for p in _all if not getattr(p, 'parse_error', None)]
        category_counts, importance_counts, sentiment_counts = {}, {}, {}
        for parsed in _ok:
            category_counts[parsed.category] = category_counts.get(parsed.category, 0) + 1
            _lvl = getattr(parsed, 'importance_level', None)
            if isinstance(_lvl, int) and not isinstance(_lvl, bool) and 1 <= _lvl <= 5:
                importance_counts[_lvl] = importance_counts.get(_lvl, 0) + 1
            sentiment_counts[parsed.sentiment_label] = sentiment_counts.get(parsed.sentiment_label, 0) + 1
        _confs = [float(p.confidence_score) for p in _ok
                  if isinstance(getattr(p, 'confidence_score', None), (int, float))
                  and not isinstance(p.confidence_score, bool)
                  and p.confidence_score == p.confidence_score
                  and abs(p.confidence_score) != float('inf')]
        return {
            'total': len(_all),
            'total_announcements': len(_all),
            'assessed': bool(_ok),
            'assessed_count': len(_ok),
            'failed_count': len(_failed),
            'degraded_count': sum(1 for p in _all
                                  if getattr(p, 'degraded', False)),
            'degraded': any(getattr(p, 'degraded', False) for p in _all),
            'category_distribution': category_counts,
            'importance_distribution': importance_counts,
            'sentiment_distribution': sentiment_counts,
            'average_confidence': (sum(_confs) / len(_confs)) if _confs else None,
            'high_importance_count': sum(
                1 for p in _ok if isinstance(getattr(p, 'importance_level', None), int)
                and not isinstance(p.importance_level, bool) and p.importance_level >= 4),
            'key_metrics_extracted': sum(1 for p in _ok if p.key_metrics),
        }
