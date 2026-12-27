"""Core package. Lazy exports (PEP 562): importing core.quant_rules /
core.api_tenancy must work headless without loguru/PyQt/ML installed."""
__all__ = ['initialize_loguru', 'BaseLogManager', 'LogLevel']

def __getattr__(name):
    if name == 'initialize_loguru':
        from .loguru_config import initialize_loguru
        return initialize_loguru
    if name in ('BaseLogManager', 'LogLevel'):
        from . import base_logger
        return getattr(base_logger, name)
    raise AttributeError(name)
