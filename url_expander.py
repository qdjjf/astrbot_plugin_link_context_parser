"""全平台短链/跳转链展开与链接规范化预处理工具。

用途：
1. 从纯文本消息或 QQ 卡片中提取 URL（兼容直发长链、短链、移动端分享链、无协议前缀链接等）。
2. 对常见短链域名（含各平台官方短链、第三方短链 t.cn / url.cn / dwz.cn / bit.ly 等）自动跟随重定向，
   将落地后的真实目标 URL 合并进匹配上下文，让对应平台解析器无论用户发的是卡片、短链还是长链都能准确命中。
"""

from __future__ import annotations

import asyncio
import re
from urllib.parse import urljoin, urlsplit

import aiohttp

from astrbot.api import logger

from .generic_web_parser import is_public_http_url

_HTTP_URL_RE = re.compile(r"https?://[^\s<>\"'\]\)）】]+", re.IGNORECASE)
_CLEAN_TAIL = ".,;:!?，。；：！？》」』\"'）】]"

# 常见需要展开跳转才能露出真实目标链接的短链 / 分享跳转域名
SHORT_LINK_HOSTS = frozenset(
    {
        # B站
        "b23.tv",
        "bili2233.cn",
        "bili22.cn",
        "bili33.cn",
        "acg.tv",
        # 抖音 / 汽水
        "v.douyin.com",
        "jx.douyin.com",
        "qishui.douyin.com",
        # 小红书
        "xhslink.com",
        "xhslink.cn",
        # 微博 / 新浪短链
        "t.cn",
        "mapp.api.weibo.cn",
        "weibo.cn",
        # 微信 / 腾讯通用短链
        "url.cn",
        "w.url.cn",
        "c.pc.qq.com",
        "qq.cn",
        # 知乎
        "link.zhihu.com",
        "zhihu.com",
        # 贴吧
        "tieba.baidu.com",
        # 音乐平台短链
        "163cn.tv",
        "163cn.link",
        "c.y.qq.com",
        "c6.y.qq.com",
        "i.y.qq.com",
        "spotify.link",
        "spoti.fi",
        "t1.kugou.com",
        "t2.kugou.com",
        "t3.kugou.com",
        "t4.kugou.com",
        # 电商 / 小说 / 社区短链
        "3.cn",
        "u.jd.com",
        "m.tb.cn",
        "e.tb.cn",
        "tb.cn",
        "p.pinduoduo.com",
        "changdunovel.com",
        "api.xiaoheihe.cn",
        # 通用第三方短链
        "dwz.cn",
        "suo.im",
        "bit.ly",
        "tinyurl.com",
        "t.co",
        "s.click.taobao.com",
        "lofter.com",
        "www.lofter.com",
    }
)

# 这些域名虽然也在列表里，但仅在特定短路径下才需要展开，避免对完整长链接多做一次无谓请求
_CONDITIONAL_EXPAND_RULES: dict[str, tuple[str, ...]] = {
    "zhihu.com": ("/s/", "/tardis/"),
    "tieba.baidu.com": ("/mo/q/", "/f?"),
    "weibo.cn": ("/sinaurl", "/status/"),
    "lofter.com": ("/lpost/", "/post/"),
    "www.lofter.com": ("/lpost/",),
    "changdunovel.com": ("/t/", "/s/"),
}

# 某些平台客户端跳转页（如淘宝 m.tb.cn / 微信中转 / 微博外链）会在 HTML/JS 里写真实跳转地址
_CLIENT_REDIRECT_PATTERNS = (
    re.compile(r"""var\s+url\s*=\s*['"](https?://[^'"]{8,2048})['"]""", re.I),
    re.compile(r"""window\.location(?:\.href)?\s*=\s*['"](https?://[^'"]{8,2048})['"]""", re.I),
    re.compile(r"""<meta[^>]+http-equiv=["']?refresh["']?[^>]+url=(https?://[^"'>\s]+)""", re.I),
)

_RESOLVE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1"
    ),
    "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9",
}


def extract_urls(text: str) -> list[str]:
    if not text:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for m in _HTTP_URL_RE.finditer(text):
        u = m.group(0).rstrip(_CLEAN_TAIL)
        if u and u not in seen:
            seen.add(u)
            out.append(u)
    return out


def should_expand_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    if host in _CONDITIONAL_EXPAND_RULES:
        path = parsed.path or ""
        return any(path.startswith(prefix) for prefix in _CONDITIONAL_EXPAND_RULES[host])
    if host in SHORT_LINK_HOSTS:
        return True
    # 泛化匹配任意类似 *.xhslink.com / *.b23.tv / *.tb.cn / *.3.cn 短链子域
    return any(
        host.endswith(suffix)
        for suffix in (".b23.tv", ".xhslink.com", ".xhslink.cn", ".tb.cn", ".3.cn", ".163cn.tv")
    )


async def resolve_redirect_url(
    url: str,
    *,
    proxy_url: str = "",
    timeout: float = 8.0,
    max_hops: int = 6,
) -> str:
    """安全跟踪短链重定向，返回最终落地 URL（失败时原样返回）。"""
    if not proxy_url and not await is_public_http_url(url):
        return url

    current = url
    timeout_obj = aiohttp.ClientTimeout(total=timeout)
    try:
        async with aiohttp.ClientSession(
            headers=_RESOLVE_HEADERS, timeout=timeout_obj
        ) as session:
            for _ in range(max_hops):
                async with session.get(
                    current,
                    allow_redirects=False,
                    proxy=proxy_url or None,
                ) as resp:
                    if 300 <= resp.status < 400:
                        loc = (resp.headers.get("Location") or "").strip()
                        if not loc:
                            break
                        nxt = urljoin(current, loc)
                        if nxt == current:
                            break
                        if not proxy_url and not await is_public_http_url(nxt):
                            break
                        current = nxt
                        continue
                    # 200 时尝试检查轻量客户端 JS/Meta 跳转（如淘宝短链 / 中转页）
                    ctype = (resp.headers.get("Content-Type") or "").lower()
                    if resp.status == 200 and "html" in ctype:
                        chunk = await resp.content.read(32768)
                        snippet = chunk.decode("utf-8", errors="replace")
                        found = ""
                        for pat in _CLIENT_REDIRECT_PATTERNS:
                            m = pat.search(snippet)
                            if m:
                                cand = m.group(1).replace(r"\/", "/").strip()
                                if cand.startswith(("http://", "https://")) and cand != current:
                                    found = cand
                                    break
                        if found:
                            current = found
                    break
    except Exception as exc:
        logger.debug(f"[链接前置解析] 短链展开跳过 ({url}): {type(exc).__name__}")
    return current


async def expand_short_urls_in_text(
    text: str,
    *,
    proxy_url: str = "",
    max_expand: int = 3,
) -> list[str]:
    """对文本中的候选短链并发展开，返回新增的落地 URL 列表。"""
    urls = extract_urls(text)
    targets = [u for u in urls if should_expand_url(u)][:max_expand]
    if not targets:
        return []

    resolved = await asyncio.gather(
        *(resolve_redirect_url(u, proxy_url=proxy_url) for u in targets),
        return_exceptions=True,
    )
    extra: list[str] = []
    seen = set(urls)
    for item in resolved:
        if isinstance(item, str) and item.startswith(("http://", "https://")) and item not in seen:
            seen.add(item)
            extra.append(item)
    return extra
