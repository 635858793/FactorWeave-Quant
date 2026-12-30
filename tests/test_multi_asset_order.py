"""
测试多资产类型支持功能
"""

import sys
import os
from pathlib import Path

# 添加项目根目录到sys.path
project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

from datetime import datetime
from core.plugin_types import AssetType
from core.trading.order_models import Order, OrderType, OrderCategory, OrderStatus, OrderQuery
from core.trading.order_repository import OrderRepository
from core.trading.order_executor import OrderExecutor
from core.trading.order_validator import OrderValidator
from core.containers import ServiceContainer
from core.events import EventBus
from loguru import logger


def test_multi_asset_order_creation():
    """多资产订单模型创建: 字段与序列化逐项断言(不落真实订单库)。"""
    cases = [
        (AssetType.STOCK_A, "000001"), (AssetType.FUTURES, "IF2403"),
        (AssetType.OPTION, "10004123"), (AssetType.CRYPTO, "BTC-USD"),
        (AssetType.FOREX, "EURUSD"), (AssetType.FUND, "519983"),
    ]
    seen = set()
    for asset_type, code in cases:
        order = Order(
            order_id=f"TEST-{code}", strategy_id="test_strategy",
            asset_type=asset_type, stock_code=code,
            order_type=OrderType.BUY, order_category=OrderCategory.LIMIT,
            order_price=10.0, order_quantity=100,
            order_status=OrderStatus.PENDING,
            create_time=datetime.now(), update_time=datetime.now(),
            user_id="test_user", account_id="test_account")
        d = order.to_dict()
        assert d["stock_code"] == code
        assert d["asset_type"] == asset_type.value
        assert d["order_price"] == 10.0 and d["order_quantity"] == 100
        assert d["order_status"] == OrderStatus.PENDING.value
        seen.add(d["asset_type"])
    assert len(seen) == len(cases)  # 六类资产互异, 不串类型


def test_multi_asset_order_query():
    """订单查询条件对象: 默认与资产过滤字段断言。"""
    q_all = OrderQuery()
    assert q_all.asset_type is None
    for at in (AssetType.STOCK_A, AssetType.FUTURES, AssetType.OPTION):
        q = OrderQuery(asset_type=at)
        assert q.asset_type is at


def test_multi_asset_order_validation():
    """测试多资产类型订单验证"""
    logger.info("\n" + "=" * 80)
    logger.info("【测试3】多资产类型订单验证")
    logger.info("=" * 80)
    
    # 初始化服务
    service_container = ServiceContainer()
    event_bus = EventBus()
    
    validator = OrderValidator(service_container, event_bus)
    
    # 测试用例
    test_cases = [
        ("股票订单（正确）", AssetType.STOCK_A, "000001", 100, 10.0, True),
        ("股票订单（数量错误）", AssetType.STOCK_A, "000001", 150, 10.0, False),
        ("期货订单（正确）", AssetType.FUTURES, "IF2403", 1, 3000.0, True),
        ("期货订单（保证金错误）", AssetType.FUTURES, "IF2403", 1, 3000.0, False),
        ("期权订单（正确）", AssetType.OPTION, "10004123", 1, 0.5, True),
        ("期权订单（行权价错误）", AssetType.OPTION, "10004123", 1, 0.5, False),
    ]
    
    logger.info("\n🔍 订单验证测试：\n")
    
    for test_name, asset_type, code, quantity, price, should_pass in test_cases:
        logger.info(f"\n{'—' * 40}")
        logger.info(f"🔍 测试验证: {test_name}")
        logger.info(f"{'—' * 40}")
        
        try:
            # 创建订单
            order = Order(
                order_id="TEST001",
                strategy_id="test_strategy",
                asset_type=asset_type,
                stock_code=code,
                order_type=OrderType.BUY,
                order_category=OrderCategory.LIMIT,
                order_price=price,
                order_quantity=quantity,
                order_status=OrderStatus.PENDING,
                create_time=datetime.now(),
                update_time=datetime.now()
            )
            
            # 设置特定字段
            if asset_type == AssetType.FUTURES:
                order.margin_ratio = 0.15 if should_pass else 1.5
            elif asset_type == AssetType.OPTION:
                if should_pass:
                    order.strike_price = 2.8
                    order.expiry_date = datetime.now().replace(year=datetime.now().year + 1)
                    order.option_type = "CALL"
                else:
                    order.strike_price = 0.0
            
            # 验证订单
            result = validator.validate_order(order)
            
            assert result.passed is should_pass, \
                f"{test_name}: 期望 passed={should_pass} 实际 {result.passed} {result.message}"
            if result.passed:
                logger.success(f"验证通过: {test_name}")
            else:
                logger.warning(f"⚠️ 验证失败: {test_name}")
                logger.info(f"   错误信息: {result.message}")
                
        except AssertionError:
            raise
        except Exception as e:
            raise AssertionError(f"验证异常: {test_name} - {e}") from e
    
    logger.info("\n" + "=" * 80)


def main():
    """主函数"""
    logger.info("\n" + "=" * 80)
    logger.info("多资产类型支持功能测试")
    logger.info("=" * 80)
    
    # 运行测试
    test_multi_asset_order_creation()
    test_multi_asset_order_query()
    test_multi_asset_order_validation()
    
    logger.info("\n" + "=" * 80)
    logger.info("所有测试完成")
    logger.info("=" * 80)


if __name__ == "__main__":
    main()
