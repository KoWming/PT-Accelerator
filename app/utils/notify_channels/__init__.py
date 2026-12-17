"""
通知渠道子包
"""
import re
from urllib.parse import quote, quote_plus

_CREDENTIAL_URL_RE = re.compile(r"(://)([^:@/\s]+):([^@/\s]+)(@)")
_QUERY_SECRET_RE = re.compile(r"(?i)([?&](?:access_token|token|secret|key|corpsecret|password|sign)=)([^&\s'\"]+)")
_TG_BOT_RE = re.compile(r"(/bot)([^/\s'\"]+)(/)")


def redact_error(exc: Exception, *secrets: str) -> str:
    """对通知渠道网络异常信息中的敏感凭据与 URL 参数进行脱敏，防止泄露至日志。"""
    text = f"{type(exc).__name__}: {exc}"
    for secret in secrets:
        s = str(secret or "").strip()
        if not s:
            continue
        for variant in {s, quote(s, safe=""), quote_plus(s)}:
            if variant:
                text = text.replace(variant, "***")
    text = _CREDENTIAL_URL_RE.sub(r"\1***:***\4", text)
    text = _QUERY_SECRET_RE.sub(r"\1***", text)
    text = _TG_BOT_RE.sub(r"\1***\3", text)
    return text
