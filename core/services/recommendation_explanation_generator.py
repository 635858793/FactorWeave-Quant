#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
推荐理由生成器

为智能推荐引擎生成推荐理由，支持多种推荐类型。
"""

from typing import Optional
import math
from loguru import logger


class RecommendationExplanationGenerator:
    """推荐理由生成器"""
    
    def __init__(self):
        """初始化推荐理由生成器"""
        self.ai_explainability_service = None
        
        try:
            from .ai_explainability_service import AIExplainabilityService
            from ..containers import get_service_container
            
            self.ai_explainability_service = get_service_container().resolve(AIExplainabilityService)
            logger.info("推荐理由生成器已初始化，AI可解释性服务已连接")
        except Exception as e:
            logger.warning(f"无法加载AI可解释性服务: {e}")
    
    @staticmethod
    def _valid_identity(value) -> bool:
        if isinstance(value, bool) or value is None:
            return False
        if isinstance(value, float) and not math.isfinite(value):
            return False
        text = str(value).strip()
        return bool(text) and text.lower() not in ("nan", "none", "null", "nat")

    def generate_explanation(self, recommendation) -> str:
        """
        生成推荐理由
        
        Args:
            recommendation: 推荐对象
            
        Returns:
            str: 推荐理由文本
        """
        if recommendation is None or not self._valid_identity(
                getattr(recommendation, 'item_id', None)):
            return "推荐身份无效（item_id缺失或非法），无法生成可信解释（degraded）"
        try:
            # 如果有AI可解释性服务且是股票类型，使用AI生成解释
            if self.ai_explainability_service and getattr(recommendation, 'asset_type', None):
                return self._generate_ai_explanation(recommendation)
            else:
                return self._generate_generic_explanation(recommendation)
        except Exception as e:
            logger.error(f"生成推荐理由失败: {e}")
            return self._generate_generic_explanation(recommendation)
    
    def _generate_ai_explanation(self, recommendation) -> str:
        """
        使用AI可解释性服务生成解释
        
        Args:
            recommendation: 推荐对象
            
        Returns:
            str: AI生成的解释
        """
        try:
            from .ai_explainability_service import ExplanationLevel
            
            # 无真实股票数据不喂空字典冒充AI解释:降级模板并标注
            stock_data = getattr(recommendation, 'stock_data', None)
            if not stock_data:
                return self._generate_generic_explanation(recommendation) + "\n（模板解释:无股票数据,未经AI分析）"
            _item = str(recommendation.item_id).strip()
            if isinstance(stock_data, dict):
                for _k in ('symbol', 'code', 'stock_code', 'item_id'):
                    if _k in stock_data and stock_data[_k] is not None:
                        if not self._valid_identity(stock_data[_k]) or \
                                str(stock_data[_k]).strip() != _item:
                            return self._generate_generic_explanation(recommendation) + \
                                "\n（模板解释:股票数据身份与推荐不一致,未经AI分析）"
                        break
            _score = getattr(recommendation, 'score', None)
            if isinstance(_score, bool) or not isinstance(_score, (int, float)) \
                    or not math.isfinite(float(_score)):
                return self._generate_generic_explanation(recommendation) + \
                    "\n（模板解释:推荐分数非法,未经AI分析）"
            selection_data = {
                'score': float(_score),
                'confidence': getattr(recommendation, 'confidence', None)
            }
            
            # 生成解释
            explanation_data = self.ai_explainability_service.generate_explanation(
                stock_code=recommendation.item_id,
                stock_data=stock_data,
                selection_data=selection_data,
                explanation_level=ExplanationLevel.SIMPLE
            )
            
            _summary = getattr(explanation_data, 'summary_text', None)
            if not isinstance(_summary, str) or not _summary.strip() \
                    or _summary.strip().lower() in ("nan", "none", "null"):
                return self._generate_generic_explanation(recommendation) + \
                    "\n（模板解释:AI摘要为空,降级）"
            return _summary
            
        except Exception as e:
            logger.warning(f"AI解释生成失败，使用通用解释: {e}")
            return self._generate_generic_explanation(recommendation) + "\n（模板解释:AI解释失败降级）"
    
    def _generate_generic_explanation(self, recommendation) -> str:
        """
        生成通用推荐理由
        
        Args:
            recommendation: 推荐对象
            
        Returns:
            str: 通用解释文本
        """
        reason_map = {
            'similar_users': "与您兴趣相似的用户也喜欢这个内容",
            'content_similarity': "此内容与您历史偏好高度相似",
            'trending': "此内容目前非常热门",
            'historical_preference': "基于您的历史偏好推荐",
            'performance_based': "基于历史表现推荐",
            'collaborative': "基于协同过滤算法推荐",
            'hybrid': "综合多种算法为您推荐"
        }
        
        _reason = getattr(recommendation, 'reason', None)
        reason_key = _reason.value if hasattr(_reason, 'value') else str(_reason)
        base_reason = reason_map.get(reason_key, "为您推荐此内容")
        
        # 添加置信度信息(未校准分数,非法值不标注等级)
        _conf = getattr(recommendation, 'confidence', None)
        import math as _math
        if isinstance(_conf, bool) or not isinstance(_conf, (int, float)) or not _math.isfinite(float(_conf)) or not 0 <= float(_conf) <= 1:
            confidence_text = "（置信度未知）"
        elif _conf > 0.8:
            confidence_text = "（高置信度,未校准）"
        elif _conf > 0.6:
            confidence_text = "（中等置信度,未校准）"
        else:
            confidence_text = "（低置信度,未校准）"
        
        explanation = f"{base_reason}{confidence_text}"
        
        # 如果有描述，添加到解释中
        _desc = getattr(recommendation, 'description', None)
        if isinstance(_desc, str) and _desc.strip() and _desc.strip().lower() not in ("nan", "none", "null"):
            explanation += f"\n{_desc}"
        
        return explanation
