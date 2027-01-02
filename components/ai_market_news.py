from openai import OpenAI
import requests
from loguru import logger

class AIMarketNewsAnalyzer:
    def __init__(self, api_key: str):
        self.api_key = api_key
        self.client = OpenAI(api_key=api_key)

    def fetch_url_content(self, url: str) -> str:
        # R7 SSRF guard: this fetches arbitrary user URLs server-side.
        from urllib.parse import urlparse
        import ipaddress, socket
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            logger.warning(f"拒绝非 http/https URL: {url}")
            return ""
        try:
            infos = socket.getaddrinfo(parsed.hostname, None)
            for info in infos:
                ip = ipaddress.ip_address(info[4][0])
                if ip.is_private or ip.is_loopback or ip.is_link_local \
                        or ip.is_reserved or ip.is_multicast:
                    logger.warning(f"拒绝内网/保留地址 URL: {url}")
                    return ""
        except Exception as e:
            logger.warning(f"URL 主机解析失败，拒绝抓取: {url} ({e})")
            return ""
        try:
            resp = requests.get(url, timeout=10, allow_redirects=False)
            if resp.status_code != 200:
                logger.warning(f"抓取失败 HTTP {resp.status_code}(含3xx不跟随): {url}")
                return ""
            resp.encoding = resp.apparent_encoding
            return resp.text
        except Exception as e:
            logger.error(f"抓取新闻内容失败: {e}")
            return ""

    def analyze(self, user_input: str = "", url: str = "") -> dict:
        try:
            content = user_input
            if url:
                content = self.fetch_url_content(url)
            if not content:
                return {"error": "无可分析内容"}
            from core.utils.prompt_guard import wrap_untrusted
            prompt = ("请对以下内容进行摘要、情感分析、投资建议和热点解读：\n"
                      + wrap_untrusted(content[:2000], '新闻内容'))
            resp = self.client.chat.completions.create(
                model="gpt-4o",
                messages=[{"role": "user", "content": prompt}],
                temperature=0.2
            )
            return {"result": resp.choices[0].message.content}
        except Exception as e:
            logger.error(f"AI行情/新闻解读失败: {e}")
            return {"error": str(e)}
