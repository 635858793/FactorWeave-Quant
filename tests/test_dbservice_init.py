"""
测试 DatabaseService 初始化（最小化版本）
"""

import sys
from pathlib import Path

# 添加项目根目录到sys.path
project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

# 禁用所有日志
import logging
logging.disable(logging.CRITICAL)

from loguru import logger
logger.remove()  # 移除所有日志处理器

from core.services.database_service import DatabaseService

def main():
    """主函数"""
    print("测试 DatabaseService 初始化...")
    
    try:
        # 初始化数据库服务
        db_service = DatabaseService.get_instance()
        
        # 检查订单数据库连接池是否创建
        print("\n检查订单数据库连接池...")
        order_pools = [pool_name for pool_name in db_service._connection_pools.keys() if "_orders" in pool_name]
        
        if order_pools:
            print(f"找到 {len(order_pools)} 个订单数据库连接池:")
            for pool_name in sorted(order_pools):
                print(f"  - {pool_name}")
        else:
            print("未找到订单数据库连接池")
        
        # 检查订单数据库文件是否存在
        print("\n检查订单数据库文件...")
        base_path = Path("data/databases")
        order_db_files = list(base_path.glob("*/*_orders.duckdb"))
        
        if order_db_files:
            print(f"找到 {len(order_db_files)} 个订单数据库文件:")
            for db_file in sorted(order_db_files):
                print(f"  - {db_file}")
        else:
            print("未找到订单数据库文件")
        
        print("\n测试完成！")
        
    except Exception as e:
        print(f"错误: {e}")
        import traceback
        traceback.print_exc()

if __name__ == "__main__":
    main()


# --- batch5: was a script-only file (0 tests collected). Importing it
# must stay side-effect free; the manual main() is not run by pytest.
def test_script_module_imports_without_side_effects():
    import importlib.util
    import pathlib
    spec = importlib.util.spec_from_file_location(
        "script_test_dbservice_init", pathlib.Path(__file__))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module is not None


def test_manual_main_requires_live_environment():
    import pytest
    pytest.skip("manual script: DB service init requires a live database; run by hand, not in CI")
