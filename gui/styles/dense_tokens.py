"""Dense PyQt design tokens (xiami): single source, replaces 17 QSS themes incrementally.
Usage: app.setStyleSheet(build_qss()) ; numbers use mono font via objectName='num'.
CN market convention: red up / green down (configurable UP/DOWN)."""
from dataclasses import dataclass

@dataclass(frozen=True)
class Tokens:
    bg: str = "#0b0f14"; surface: str = "#11161d"; surface2: str = "#161d27"
    border: str = "#232c38"; text: str = "#dbe2ec"; muted: str = "#8a97a8"
    accent: str = "#2f81f7"; up: str = "#f85149"; down: str = "#3fb950"
    warn: str = "#d29922"; row_h: int = 22; font_px: int = 12; radius: int = 4
    pad: int = 4; header_h: int = 28; status_h: int = 22

T = Tokens()

def build_qss(t: Tokens = T) -> str:
    return f"""
*{{font-size:{t.font_px}px;color:{t.text}}}
QMainWindow,QWidget{{background:{t.bg}}}
QMenuBar,QStatusBar{{background:{t.surface};border-bottom:1px solid {t.border};min-height:{t.header_h}px}}
QMenuBar::item:selected,QMenu::item:selected{{background:{t.surface2}}}
QMenu{{background:{t.surface};border:1px solid {t.border}}}
QDockWidget::title{{background:{t.surface};padding:3px 6px;border-bottom:1px solid {t.border}}}
QTabWidget::pane{{border:1px solid {t.border}}}
QTabBar::tab{{background:{t.surface};padding:4px 10px;border:1px solid {t.border}}}
QTabBar::tab:selected{{background:{t.surface2};border-bottom:2px solid {t.accent}}}
QTreeWidget,QTableWidget,QTableView,QListWidget{{background:{t.surface};alternate-background-color:{t.surface2};
 gridline-color:{t.border};selection-background-color:#1f3a5f;outline:0}}
QTreeWidget::item,QTableWidget::item{{min-height:{t.row_h}px;padding:1px 4px}}
QHeaderView::section{{background:{t.surface2};color:{t.muted};border:0;border-right:1px solid {t.border};padding:3px 6px}}
QPushButton{{background:{t.surface2};border:1px solid {t.border};border-radius:{t.radius}px;padding:3px 10px}}
QPushButton:hover{{border-color:{t.accent}}} QPushButton:pressed{{background:#1c2735}}
QLineEdit,QComboBox,QSpinBox{{background:{t.surface};border:1px solid {t.border};border-radius:{t.radius}px;padding:3px 6px}}
QLineEdit:focus,QComboBox:focus{{border-color:{t.accent}}}
QProgressBar{{background:{t.surface2};border:0;height:6px;border-radius:3px;text-align:center}}
QProgressBar::chunk{{background:{t.accent};border-radius:3px}}
QSplitter::handle{{background:{t.border};width:1px;height:1px}}
QScrollBar:vertical{{background:transparent;width:8px}} QScrollBar::handle:vertical{{background:{t.border};border-radius:4px}}
QLabel#num{{font-family:'JetBrains Mono','Consolas',monospace}}
QLabel#up{{color:{t.up}}} QLabel#down{{color:{t.down}}} QLabel#muted{{color:{t.muted}}}
*:focus{{outline:1px solid {t.accent}}}
"""
