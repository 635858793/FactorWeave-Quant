"""Accessibility + icon fallbacks for dense PyQt UI (no feature removed).

apply_accessible_names(root): every button/input/combo/table without an
accessibleName gets one from its text/placeholder/tooltip/objectName, so
screen readers + keyboard focus order work across the 50+ dialogs without
editing each one. Call after building a window/dialog (drawer or dialog).
"""
from __future__ import annotations


def apply_accessible_names(root) -> int:
    from PyQt5.QtWidgets import (QAbstractButton, QComboBox, QLineEdit,
                                 QSpinBox, QDoubleSpinBox, QTableWidget,
                                 QTreeWidget, QListWidget, QTabWidget, QSlider, QDateEdit, QTextEdit, QPlainTextEdit)
    kinds = (QAbstractButton, QComboBox, QLineEdit, QSpinBox,
             QDoubleSpinBox, QTableWidget, QTreeWidget, QListWidget, QTabWidget, QSlider, QDateEdit, QTextEdit, QPlainTextEdit)
    n = 0
    for w in root.findChildren(object):
        if not isinstance(w, kinds) or w.accessibleName():
            continue
        label = ""
        for attr in ("text", "placeholderText", "toolTip", "windowTitle", "objectName"):
            fn = getattr(w, attr, None)
            if callable(fn):
                try:
                    label = (fn() or "").strip()
                except Exception:
                    label = ""
            if label:
                break
        if not label:
            label = type(w).__name__
        w.setAccessibleName(label[:80])
        if not w.accessibleDescription():
            w.setAccessibleDescription(label[:120])
        n += 1
    return n


def fallback_icon(kind: str):
    """Real icon without asset files: Qt standard pixmaps (icons/ only has logo)."""
    from PyQt5.QtWidgets import QApplication, QStyle
    mapping = {
        "open": QStyle.SP_DialogOpenButton, "save": QStyle.SP_DialogSaveButton,
        "close": QStyle.SP_DialogCloseButton, "refresh": QStyle.SP_BrowserReload,
        "search": QStyle.SP_FileDialogContentsView, "run": QStyle.SP_MediaPlay,
        "stop": QStyle.SP_MediaStop, "settings": QStyle.SP_FileDialogDetailedView,
        "warning": QStyle.SP_MessageBoxWarning, "info": QStyle.SP_MessageBoxInformation,
        "folder": QStyle.SP_DirIcon, "file": QStyle.SP_FileIcon,
    }
    app = QApplication.instance()
    if app is None:
        return None
    return app.style().standardIcon(mapping.get(kind, QStyle.SP_FileIcon))
