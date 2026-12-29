"""Utils Package (R6: 懒加载, 无头/API 部署不被 PyQt 主题/配置拖垮)."""
import importlib as _importlib

_LAZY = {
    'ThemeManager': '.theme', 'get_theme_manager': '.theme',
    'Theme': '.theme', 'ThemeConfig': '.theme',
    'ConfigManager': '.config_manager',
    'TradingConfig': '.config_types', 'DataConfig': '.config_types',
    'LoggingConfig': '.config_types',
    'LoguruExceptionHandler': '.exception_handler',
    'setup_exception_handler': '.exception_handler',
    'suppress_warnings': '.warning_suppressor',
}
__all__ = list(_LAZY)


def __getattr__(name):
    if name in _LAZY:
        return getattr(_importlib.import_module(_LAZY[name], __package__), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
