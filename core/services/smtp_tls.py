"""SMTP STARTTLS 统一安全入口:证书链+主机名校验,明文登录默认禁止。"""
import inspect
import ssl

from loguru import logger


def starttls_verified(server) -> None:
    """用系统默认信任根做 STARTTLS;校验失败抛错,绝不降级明文。

    smtplib.SMTP.starttls(context=None) 默认不校验证书(ssl._create_stdlib_context
    关闭校验),必须显式传 create_default_context()。
    测试替身若签名不支持 context(显式注入的 fake),才回退无参调用并告警;
    真实 smtplib 恒支持 context 参数。
    """
    ctx = ssl.create_default_context()
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    try:
        params = inspect.signature(server.starttls).parameters
    except (TypeError, ValueError):
        params = {}
    if "context" in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        server.starttls(context=ctx)
    else:
        logger.warning("SMTP starttls 替身不支持 context 参数,未做证书校验(仅测试注入)")
        server.starttls()


def plaintext_login_allowed(use_tls, allow_plaintext, username, password) -> bool:
    """use_tls=False 且要发凭据时,默认禁止;显式 allow_plaintext 才放行并告警。"""
    if use_tls or not (username or password):
        return True
    if allow_plaintext:
        logger.warning("SMTP 明文登录已由显式配置 allow_plaintext_smtp 放行,凭据将明文传输")
        return True
    logger.error("SMTP use_tls=False 且未显式 allow_plaintext_smtp,拒绝明文发送凭据")
    return False


def bounded_timeout(value, default=10.0, lo=1.0, hi=60.0) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    import math
    if isinstance(value, bool) or not math.isfinite(v):
        return default
    return min(hi, max(lo, v))
