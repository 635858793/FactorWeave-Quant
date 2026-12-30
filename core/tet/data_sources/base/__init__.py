"""
TET数据源基础组件（未实现骨架，见 core/tet/__init__.py）
"""
# 未实现骨架：原 try/except 悬空 import（目标模块从未存在）已移除，
# 导出名保留为 None 以兼容既有引用，调用方须判 None，不得冒充可用。

ITETDataSource = None
TETDataSourceCapability = None
TETAdapterBase = None
TETPluginValidator = None

__all__ = [
    'ITETDataSource',
    'TETDataSourceCapability',
    'TETAdapterBase',
    'TETPluginValidator'
]
