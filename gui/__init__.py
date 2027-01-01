"""
GUI Package

This package contains the graphical user interface components.
"""
import importlib as _importlib

__all__ = [
    'dialogs',
    'widgets',
    'panels'
]


def __getattr__(name):
    if name in __all__:
        return _importlib.import_module(f'.{name}', __name__)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
