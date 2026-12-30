"""
TET (Transform-Extract-Transform) 统一数据源框架（未实现骨架）

原设计：传统数据源的 TET 化改造、插件化数据源管理、统一数据接口、
智能路由与故障转移。pipeline/ 与 data_sources/registry/ 等实现模块
从未落地，本包当前不提供任何可用功能。
"""
# 未实现骨架：原 try/except 悬空 import（目标模块从未存在）已移除，
# 导出名保留为 None 以兼容既有引用，调用方须判 None，不得冒充可用。

EnhancedTETDataPipeline = None
TETProviderRegistry = None
TETProviderFactory = None

__all__ = [
    'EnhancedTETDataPipeline',
    'TETProviderRegistry',
    'TETProviderFactory'
]

__version__ = '1.0.0'
