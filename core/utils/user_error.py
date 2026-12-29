"""Central user-facing error dialog: sanitized message + error code.

R3: ~356 QMessageBox calls interpolated raw {e}/str(e) (paths, SQL,
credentials can leak into screenshots). New code should use this;
existing call sites migrate gradually (registered residual).
"""
import re
import uuid

from loguru import logger

_SECRET = re.compile(r"(?i)(password|token|secret|api[_-]?key)\s*[:=]\s*\S+")


def sanitize(text) -> str:
    t = _SECRET.sub(r"\1=***", str(text))
    t = re.sub(r'(?i)("(?:api[_-]?key|token|secret|password)"\s*:\s*")[^"]+', r'\1***', t)
    t = re.sub(r'(?i)Bearer\s+\S+', 'Bearer ***', t)
    t = re.sub(r'(?i)(Authorization\s*:\s*)\S+(?:\s+\S+)?', r'\1***', t)
    t = re.sub(r'://[^/@\s]+:[^/@\s]+@', '://***:***@', t)
    t = re.sub(r"/(?:home|Users|opt|etc|var|root|tmp)/[^\s'\"]+", "<path>", t)
    t = re.sub(r"[A-Za-z]:\\[^\s'\"]+", "<path>", t)
    t = re.sub(r'\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b', '<ip>', t)
    t = re.sub(r'(?i)\b(SELECT|INSERT INTO|UPDATE|DELETE FROM|DROP TABLE)\b[^;\n]*',
               '<sql>', t)
    return t[:300]


def show_user_error(parent, title, exc, context="", level="critical"):
    code = uuid.uuid4().hex[:8]
    logger.opt(exception=exc if isinstance(exc, BaseException) else None).error(
        f"[{code}] {context} {exc}")
    try:
        from PyQt5.QtWidgets import QMessageBox
        getattr(QMessageBox, level if level in ("critical", "warning", "information") else "critical")(
            parent, title,
                             f"{sanitize(context) + chr(10) if context else ''}{sanitize(exc)}\n\n错误码: {code}（详情见日志）")
    except Exception:
        pass
    return code
