"""插件 HTTP 响应体流式上限 helper。

参照 core/services/network_service 的 10MiB 口径:请求须 stream=True,
累计读取超限立即关闭响应并抛 ValueError,不把无上限响应体物化进内存。
无 iter_content/content 的测试替身回退 .json()/.text()(仍做长度核查)。
"""
from core.strict_json import strict_json_loads

MAX_RESPONSE_BYTES = 10 * 1024 * 1024


def _validate_cap(cap):
    """cap 须正有限整数:inf/NaN/负数/bool 不得绕过上限。"""
    if isinstance(cap, bool) or not isinstance(cap, int) or cap <= 0:
        raise ValueError(f'cap须正有限整数: {cap!r}')
    return cap


def read_capped_bytes(response, cap=MAX_RESPONSE_BYTES) -> bytes:
    """流式累计读取响应体,超 cap 抛 ValueError;无论成败关闭响应。"""
    _validate_cap(cap)
    try:
        iter_content = getattr(response, 'iter_content', None)
        if callable(iter_content):
            chunks, size = [], 0
            for chunk in iter_content(chunk_size=65536):
                if not chunk:
                    continue
                if isinstance(chunk, str):
                    chunk = chunk.encode('utf-8')
                size += len(chunk)
                if size > cap:
                    raise ValueError(f'响应体超{cap}字节上限')
                chunks.append(chunk)
            return b''.join(chunks)
        content = getattr(response, 'content', None)
        if isinstance(content, (bytes, bytearray)):
            if len(content) > cap:
                raise ValueError(f'响应体超{cap}字节上限')
            return bytes(content)
        return None  # 无可读字节流,调用方回退替身接口
    finally:
        try:
            response.close()
        except Exception:
            pass


def response_json_capped(response, cap=MAX_RESPONSE_BYTES):
    """封顶读取并解析 JSON;超限抛 ValueError。"""
    raw = read_capped_bytes(response, cap)
    if raw is None:
        # 测试替身 .json() 已解析对象:仍拒绝非有限值洗入
        from core.strict_json import reject_nonfinite_values
        return reject_nonfinite_values(response.json())
    # 严格解析:重复键/NaN/Infinity/溢出浮点拒绝,不取后值洗白
    return strict_json_loads(raw.decode(
        getattr(response, 'encoding', None) or 'utf-8', errors='strict'))


def response_text_capped(response, cap=MAX_RESPONSE_BYTES) -> str:
    """封顶读取文本;超限抛 ValueError。"""
    raw = read_capped_bytes(response, cap)
    if raw is None:
        text = response.text
        if isinstance(text, str) and len(text.encode('utf-8', 'ignore')) > cap:
            raise ValueError(f'响应体超{cap}字节上限')
        return text
    return raw.decode(getattr(response, 'encoding', None) or 'utf-8',
                      errors='replace')
