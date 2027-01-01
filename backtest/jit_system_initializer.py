"""
JIT系统初始化模块
在系统启动时自动加载配置并初始化JIT系统
"""

from loguru import logger
from pathlib import Path


def initialize_jit_system():
    """初始化JIT系统
    
    在系统启动时自动执行以下操作：
    1. 加载JIT配置文件
    2. 根据配置启用/禁用JIT优化
    3. 自动发现并注册JIT函数
    4. 导入AutoJIT函数到JIT优化器
    """
    _failures = []
    try:
        logger.info("=" * 60)
        logger.info("开始初始化JIT系统")
        logger.info("=" * 60)
        
        # 1. 加载JIT配置
        try:
            from backtest.jit_config_manager import jit_config_manager
            
            config_loaded = jit_config_manager.load_config()
            if config_loaded:
                logger.info("JIT配置文件加载成功")
                
                # 获取全局配置
                global_config = jit_config_manager.get_global_config()
                jit_enabled = global_config.get('enabled', False)
                
                logger.info(f"JIT优化配置: {'启用' if jit_enabled else '禁用'}")
                logger.info(f"缓存配置: {'启用' if global_config.get('cache_enabled', False) else '禁用'}")
                logger.info(f"快速数学运算: {'启用' if global_config.get('fastmath_enabled', False) else '禁用'}")
                logger.info(f"并行计算: {'启用' if global_config.get('parallel_enabled', False) else '禁用'}")
            else:
                _failures.append("JIT配置加载失败"); logger.warning("JIT配置文件加载失败，使用禁用默认配置")
        except Exception as e:
            _failures.append("加载JIT配置失败"); logger.warning(f"加载JIT配置失败: {e}")
        
        # 2. 初始化AutoJIT系统
        try:
            from backtest.auto_jit_decorator import (
                auto_jit_instance,
                enable_auto_jit,
                disable_auto_jit,
                is_auto_jit_enabled
            )
            
            # 根据配置设置AutoJIT状态
            autojit_enabled = False  # 配置未知fail-closed
            try:
                autojit_enabled = jit_config_manager.is_jit_enabled()
            except Exception as e:
                logger.debug(f"JIT配置/状态获取失败: {e}")
            
            if autojit_enabled:
                enable_auto_jit()
                logger.info("AutoJIT系统已启用")
            else:
                disable_auto_jit()
                logger.info("AutoJIT系统已禁用")
            
            # 获取AutoJIT摘要
            summary = auto_jit_instance.get_summary()
            logger.info(f"AutoJIT系统摘要: {summary}")
            
        except Exception as e:
            _failures.append("初始化AutoJIT系统失败"); logger.warning(f"初始化AutoJIT系统失败: {e}")
        
        # 3. 初始化JIT优化器
        try:
            from backtest.jit_optimizer import jit_optimizer
            
            # 根据配置设置JIT优化器状态
            jit_optimizer_enabled = False
            try:
                jit_optimizer_enabled = jit_config_manager.is_jit_enabled()
            except Exception as e:
                logger.debug(f"JIT配置/状态获取失败: {e}")
            
            if jit_optimizer_enabled:
                jit_optimizer.enable()
                logger.info("JIT优化器已启用")
            else:
                jit_optimizer.disable()
                logger.info("JIT优化器已禁用")
            
            # 获取JIT优化器统计
            stats = jit_optimizer.get_stats()
            logger.info(f"JIT优化器统计: 编译函数数={stats['compile_count']}, 编译时间={stats['compile_time']:.2f}s")
            
        except Exception as e:
            _failures.append("初始化JIT优化器失败"); logger.warning(f"初始化JIT优化器失败: {e}")
        
        # 4. 自动发现并注册函数
        try:
            if jit_config_manager.is_jit_enabled() and jit_config_manager.is_auto_discovery_enabled():
                logger.info("开始自动发现JIT函数...")
                
                auto_discovery_modules = jit_config_manager.get_auto_discovery_modules()
                
                for module_config in auto_discovery_modules:
                    if __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(module_config.get('enabled', False)):  # 字符串false不自动发现
                        module_name = module_config.get('name')
                        pattern = module_config.get('pattern', 'calculate_')
                        description = module_config.get('description', module_name)
                        
                        try:
                            registered = jit_optimizer.auto_discover_and_register(module_name, pattern)
                            if registered is None or not isinstance(registered, (list, tuple)):
                                _failures.append(f"自动发现模块{module_name}返回非法:{type(registered).__name__}")
                                logger.warning(f"自动发现模块 {module_name} 返回非法(非list): {registered!r}")
                            elif registered:
                                logger.info(f"自动发现模块 {description} ({module_name}): 注册了 {len(registered)} 个函数")
                            else:
                                logger.info(f"自动发现模块 {description} ({module_name}): 注册了 0 个函数")
                        except Exception as e:
                            _failures.append(f"自动发现模块{module_name}失败"); logger.warning(f"自动发现模块 {module_name} 失败: {e}")
            else:
                logger.info("自动发现功能已禁用")
            
        except Exception as e:
            _failures.append("自动发现JIT函数失败"); logger.warning(f"自动发现JIT函数失败: {e}")
        
        # 5. 导入AutoJIT函数到JIT优化器
        try:
            imported_count = jit_optimizer.import_from_auto_jit() if jit_config_manager.is_jit_enabled() else 0
            if isinstance(imported_count,bool) or not isinstance(imported_count,int) or imported_count < 0:
                _failures.append("导入AutoJIT函数返回非法计数")
            elif imported_count > 0:
                logger.info(f"从AutoJIT系统导入了 {imported_count} 个函数到JIT优化器")
        except Exception as e:
            _failures.append("导入AutoJIT函数到JIT优化器失败"); logger.warning(f"导入AutoJIT函数到JIT优化器失败: {e}")
        
        # 6. 显示最终状态
        logger.info("=" * 60)
        logger.info("JIT系统初始化完成" if not _failures else f"JIT系统初始化部分失败: {_failures}")
        logger.info("=" * 60)
        
        # 显示JIT使用情况
        try:
            jit_usage = jit_optimizer.get_jit_usage()
            logger.info(f"JIT函数总数: {len(jit_usage['functions'])}")
            logger.info(f"JIT函数列表: {list(jit_usage['function_names'].values())}")
        except Exception as e:
            logger.warning(f"获取JIT使用情况失败: {e}")
        
        return not _failures
    except Exception as e:
        logger.error(f"JIT系统初始化失败: {e}")
        return False


def get_jit_system_status():
    """获取JIT系统状态
    
    Returns:
        Dict[str, Any]: JIT系统状态信息
    """
    status = {
        'autojit_enabled': False,
        'jit_optimizer_enabled': False,
        'autojit_functions': 0,
        'jit_optimizer_functions': 0,
        'config_loaded': False
    }
    
    try:
        # AutoJIT状态
        from backtest.auto_jit_decorator import is_auto_jit_enabled, get_auto_jit_summary
        status['autojit_enabled'] = is_auto_jit_enabled()
        summary = get_auto_jit_summary()
        status['autojit_functions'] = summary.get('total_functions', 0)
    except Exception as e:
        logger.debug(f"JIT配置/状态获取失败: {e}")
    
    try:
        # JIT优化器状态
        from backtest.jit_optimizer import jit_optimizer
        status['jit_optimizer_enabled'] = jit_optimizer.is_enabled()
        stats = jit_optimizer.get_stats()
        status['jit_optimizer_functions'] = stats.get('compile_count', 0)
    except Exception as e:
        logger.debug(f"JIT配置/状态获取失败: {e}")
    
    try:
        # 配置状态
        from backtest.jit_config_manager import jit_config_manager
        status['config_loaded'] = not getattr(jit_config_manager,'last_config_error',None) and bool(jit_config_manager._config)
    except Exception as e:
        logger.debug(f"JIT配置/状态获取失败: {e}")
    
    return status


# 自动初始化（当模块被导入时）
if __name__ != "__main__":
    initialize_jit_system()
