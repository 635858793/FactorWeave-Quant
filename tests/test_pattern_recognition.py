"""
形态识别功能单元测试
"""
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pandas as pd
import numpy as np
from datetime import datetime, timedelta

def create_test_kdata(length=100):
    """创建测试用K线数据"""
    dates = [datetime.now() - timedelta(days=i) for i in range(length-1, -1, -1)]
    
    np.random.seed(42)
    base_price = 100
    prices = base_price + np.cumsum(np.random.randn(length) * 2)
    
    data = {
        'date': dates,
        'open': prices * 0.99,
        'high': prices * 1.02,
        'low': prices * 0.98,
        'close': prices,
        'volume': np.random.randint(1000000, 10000000, length)
    }
    
    df = pd.DataFrame(data)
    df.set_index('date', inplace=True)
    return df


def _check_pattern_manager():
    """测试PatternManager"""
    print("\n=== 测试 PatternManager ===")
    
    from analysis.pattern_manager import PatternManager
    
    pm = PatternManager()
    
    # 测试获取所有形态
    all_patterns = pm.get_all_patterns(active_only=True)
    print(f"获取到 {len(all_patterns)} 个激活的形态")
    
    # 测试按类别获取
    categories = pm.get_categories()
    print(f"获取到 {len(categories)} 个类别: {categories}")
    
    # 测试获取单个形态配置
    test_patterns = ['doji', 'hammer', 'marubozu']
    for pattern_name in test_patterns:
        config = pm.get_pattern_config(pattern_name)
        if config:
            print(f"  找到形态: {pattern_name} -> {config.name} ({config.english_name})")
        else:
            print(f"  未找到形态: {pattern_name}")
    
    return pm


import pytest as _pytest

@_pytest.fixture
def pm():
    from analysis.pattern_manager import PatternManager
    return PatternManager()


def _check_pattern_recognition(pm):
    """测试形态识别器"""
    print("\n=== 测试形态识别器 ===")
    
    from analysis.pattern_recognition import EnhancedPatternRecognizer
    
    # 创建测试数据
    kdata = create_test_kdata(100)
    print(f"测试K线数据: {len(kdata)} 根")
    
    # 创建识别器
    recognizer = EnhancedPatternRecognizer(debug_mode=True)
    
    # 测试指定形态类型
    pattern_types = ['doji', 'hammer', 'marubozu', 'double_top', 'double_bottom']
    print(f"\n识别形态: {pattern_types}")
    
    # 执行识别
    results = recognizer.identify_patterns(
        kdata,
        confidence_threshold=0.5,
        pattern_types=pattern_types
    )
    
    print(f"识别结果: 发现 {len(results)} 个形态")
    
    for r in results[:5]:
        print(f"  - {getattr(r, 'pattern_type', 'unknown')}: 置信度={r.confidence:.2f}")
    
    return results


def test_pattern_algorithm():
    """形态配置真实存在、成功率无实测为None、识别返回列表且置信在[0,1]"""
    from analysis.pattern_manager import PatternManager
    from analysis.pattern_recognition import EnhancedPatternRecognizer

    pm = PatternManager()
    config = pm.get_pattern_config('doji')
    assert config is not None
    assert config.english_name == 'doji'
    # 无已结算历史样本时成功率必须为None,不得是种子编造值
    assert config.success_rate is None
    assert pm.get_pattern_config('pennant') is None  # 未注册形态不编造配置

    recognizer = EnhancedPatternRecognizer(debug_mode=False)
    results = recognizer.identify_patterns(
        create_test_kdata(100), confidence_threshold=0.5,
        pattern_types=['doji', 'hammer', 'marubozu'])
    assert isinstance(results, list)
    for r in results:
        assert 0.0 <= r.confidence <= 1.0


if __name__ == '__main__':
    print("=" * 50)
    print("形态识别功能单元测试")
    print("=" * 50)
    
    # 测试1: PatternManager
    pm = _check_pattern_manager()
    
    # 测试2: 形态识别器
    results = _check_pattern_recognition(pm)
    
    # 测试3: 形态算法
    test_pattern_algorithm()
    
    print("\n" + "=" * 50)
    print("测试完成")
    print("=" * 50)


def test_pattern_manager():
    result = _check_pattern_manager()
    patterns = result.get_all_patterns(active_only=True)
    assert len(patterns) >= 20
    assert {p.english_name for p in patterns} >= {'doji', 'hammer', 'double_top'}
    assert all(p.success_rate is None for p in patterns)


def test_pattern_recognition(pm):
    result = _check_pattern_recognition(pm)
    assert isinstance(result, list)
    for r in result:
        assert 0.0 <= r.confidence <= 1.0
