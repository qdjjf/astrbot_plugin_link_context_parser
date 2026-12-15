"""通用网页兜底解析器。

当消息中的 URL 未命中任何专用平台解析器时，直接请求该网页并提取标题、摘要、正文与配图；
具备基础 SSRF 防护（拦截内网/回环/保留 IP）、自动编码检测、静态 HTML 解析以及必要时的无头浏览器渲染回退。
"""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
from dataclasses import dataclass, field
from functools import partial
from typing import Any
from urllib.parse import urljoin, urlsplit

import aiohttp
from bs4 import BeautifulSoup
from bs4.element import Tag

from astrbot.api import logger

from .browser_manager import ensure_headless_browser

_URL_RE = re.compile(r"https?://[^\s<>\"'\]\)）】]+", re.IGNORECASE)
_CLEAN_TAIL = ".,;:!?，。；：！？》」』\"'）】]"

# 忽略静态二进制直链（避免把安装包、纯音视频或纯图片当成网页去抓正文）
_BINARY_EXTENSIONS = frozenset(
    {
        ".jpg",
        ".jpeg",
        ".png",
        ".gif",
        ".webp",
        ".bmp",
        ".ico",
        ".svg",
        ".mp4",
        ".mov",
        ".avi",
        ".mkv",
        ".webm",
        ".flv",
        ".mp3",
        ".wav",
        ".flac",
        ".ogg",
        ".m4a",
        ".zip",
        ".rar",
        ".7z",
        ".tar",
        ".gz",
        ".pdf",
        ".exe",
        ".apk",
        ".dmg",
        ".iso",
    }
)

_DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/132.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,text/plain;q=0.8,*/*;q=0.5",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

# 典型需要 JS 渲染的壳页面特征
_JS_SHELL_MARKERS = (
    "please enable javascript",
    "enable javascript to run",
    "you need to enable javascript",
    "just a moment...",
    "checking your browser",
    "cf-browser-verification",
)


@dataclass
class GenericWebParseResult:
    platform: str = "generic_web"
    display_name: str = "网页内容"
    title: str = ""
    author: str = ""
    site_name: str = ""
    description: str = ""
    text: str = ""
    images: list[str] = field(default_factory=list)
    source_url: str = ""
    final_url: str = ""
    error: str = ""


def _is_forbidden_ip(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


async def is_public_http_url(url: str) -> bool:
    """校验 URL 为公网 HTTP(S) 地址，防止访问内网或回环服务。"""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    if parsed.scheme.lower() not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").strip().lower()
    if not host or host in {"localhost", "localhost.localdomain"} or host.endswith(".local"):
        return False

    try:
        ipaddress.ip_address(host)
        return not _is_forbidden_ip(host)
    except ValueError:
        pass

    loop = asyncio.get_running_loop()
    try:
        infos = await asyncio.wait_for(
            loop.getaddrinfo(host, parsed.port or (443 if parsed.scheme.lower() == "https" else 80), type=socket.SOCK_STREAM),
            timeout=5.0,
        )
    except Exception:
        # DNS 暂时失败时交给后续请求统一报错，若配置了代理也可能由代理解析域名
        return True
    for info in infos:
        addr = info[4][0]
        if _is_forbidden_ip(addr):
            return False
    return True


def _clean_whitespace(text: str) -> str:
    lines = [re.sub(r"[ \t\r\f\v]+", " ", line).strip() for line in text.splitlines()]
    compact: list[str] = []
    blank_streak = 0
    for line in lines:
        if not line:
            blank_streak += 1
            if blank_streak <= 1 and compact:
                compact.append("")
        else:
            blank_streak = 0
            compact.append(line)
    return "\n".join(compact).strip()


def _extract_html_content(html: str, base_url: str) -> dict[str, Any]:
    soup = BeautifulSoup(html, "html.parser")

    def meta_content(*selectors: tuple[str, str]) -> str:
        for attr, val in selectors:
            tag = soup.find("meta", attrs={attr: re.compile(rf"^{re.escape(val)}$", re.I)})
            if isinstance(tag, Tag):
                content = str(tag.get("content") or "").strip()
                if content:
                    return content
        return ""

    og_title = meta_content(("property", "og:title"), ("name", "twitter:title"))
    doc_title = soup.title.get_text(" ", strip=True) if soup.title else ""
    h1_tag = soup.find("h1")
    h1_title = h1_tag.get_text(" ", strip=True) if isinstance(h1_tag, Tag) else ""
    title = og_title or doc_title or h1_title

    site_name = meta_content(("property", "og:site_name"), ("name", "application-name"))
    author = meta_content(
        ("name", "author"),
        ("property", "article:author"),
        ("name", "twitter:creator"),
    )
    description = meta_content(
        ("property", "og:description"),
        ("name", "description"),
        ("name", "twitter:description"),
    )

    images: list[str] = []
    seen_imgs: set[str] = set()

    def push_img(raw: str) -> None:
        raw = (raw or "").strip()
        if not raw or raw.startswith(("data:", "javascript:", "blob:")):
            return
        full = urljoin(base_url, raw)
        if not full.startswith(("http://", "https://")):
            return
        if full not in seen_imgs:
            seen_imgs.add(full)
            images.append(full)

    og_img = meta_content(("property", "og:image"), ("name", "twitter:image"))
    if og_img:
        push_img(og_img)

    # 移除明显无关节点
    for tag_name in ("script", "style", "noscript", "svg", "iframe", "canvas", "template"):
        for node in soup.find_all(tag_name):
            node.decompose()

    # 优先挑选主正文容器
    main_container: Tag | None = None
    best_score = 0
    for selector in (
        "article",
        "main",
        "[role='main']",
        ".article-content",
        ".post-content",
        ".entry-content",
        ".markdown-body",
        "#content",
        ".content",
    ):
        for cand in soup.select(selector):
            if not isinstance(cand, Tag):
                continue
            txt_len = len(cand.get_text(" ", strip=True))
            if txt_len > best_score:
                best_score = txt_len
                main_container = cand

    if main_container is None or best_score < 80:
        for noise_name in ("nav", "header", "footer", "aside", "form"):
            for node in soup.find_all(noise_name):
                node.decompose()
        main_container = soup.body if isinstance(soup.body, Tag) else soup

    for img in main_container.find_all("img"):
        if not isinstance(img, Tag):
            continue
        src = str(
            img.get("data-original")
            or img.get("data-src")
            or img.get("src")
            or ""
        ).strip()
        if not src:
            continue
        # 跳过明显的极小图标
        w = str(img.get("width") or "").strip()
        h = str(img.get("height") or "").strip()
        if (w.isdigit() and int(w) < 64) or (h.isdigit() and int(h) < 64):
            continue
        push_img(src)
        if len(images) >= 8:
            break

    # 按块级语义提取较整齐的正文文本
    text_blocks: list[str] = []
    seen_lines: set[str] = set()
    for node in main_container.find_all(["h1", "h2", "h3", "p", "li", "blockquote", "pre"]):
        if not isinstance(node, Tag):
            continue
        txt = _clean_whitespace(node.get_text(" ", strip=True))
        if len(txt) < 2 or txt in seen_lines:
            continue
        seen_lines.add(txt)
        text_blocks.append(txt)

    body_text = "\n".join(text_blocks).strip()
    if len(body_text) < 80:
        body_text = _clean_whitespace(main_container.get_text("\n", strip=True))

    return {
        "title": title.strip(),
        "author": author.strip(),
        "site_name": site_name.strip(),
        "description": description.strip(),
        "text": body_text,
        "images": images,
    }


class GenericWebParser:
    """通用网页兜底抓取器（静态 HTTP 优先，必要时回退无头浏览器渲染）。"""

    MAX_HTML_BYTES = 3 * 1024 * 1024

    def __init__(
        self,
        *,
        proxy_url: str = "",
        browser_fallback: bool = True,
        auto_install_browser: bool = True,
    ):
        self.proxy_url = (proxy_url or "").strip()
        self.browser_fallback = bool(browser_fallback)
        self.auto_install_browser = bool(auto_install_browser)

    @classmethod
    def find_url(cls, text: str) -> str:
        """从文本中提取首个适合网页抓取的 HTTP(S) 链接。"""
        if not text:
            return ""
        for match in _URL_RE.finditer(text):
            candidate = match.group(0).rstrip(_CLEAN_TAIL)
            try:
                parsed = urlsplit(candidate)
            except ValueError:
                continue
            if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
                continue
            path_lower = (parsed.path or "").lower()
            if any(path_lower.endswith(ext) for ext in _BINARY_EXTENSIONS):
                continue
            return candidate
        return ""

    async def _fetch_static(
        self, url: str, *, timeout: float
    ) -> tuple[int, str, str, str]:
        """返回 (status, content_type, final_url, body_text)。"""
        timeout_obj = aiohttp.ClientTimeout(total=timeout)
        async with aiohttp.ClientSession(
            headers=_DEFAULT_HEADERS, timeout=timeout_obj
        ) as session:
            async with session.get(
                url,
                allow_redirects=True,
                proxy=self.proxy_url or None,
            ) as resp:
                final_url = str(resp.url)
                if not self.proxy_url and not await is_public_http_url(final_url):
                    raise ValueError("目标链接跳转到非公网地址，已拦截")
                ctype = (resp.headers.get("Content-Type") or "").lower()
                if ctype and not any(
                    k in ctype
                    for k in ("text/", "html", "xml", "json", "xhtml")
                ):
                    return resp.status, ctype, final_url, ""
                chunks: list[bytes] = []
                total = 0
                async for chunk in resp.content.iter_chunked(64 * 1024):
                    total += len(chunk)
                    if total > self.MAX_HTML_BYTES:
                        break
                    chunks.append(chunk)
                raw = b"".join(chunks)
                enc = resp.charset or "utf-8"
                try:
                    text = raw.decode(enc, errors="replace")
                except LookupError:
                    text = raw.decode("utf-8", errors="replace")
                return resp.status, ctype, final_url, text

    async def _fetch_with_browser(
        self, url: str, *, timeout: float
    ) -> tuple[str, str]:
        ready, launch_kwargs = await ensure_headless_browser(
            auto_install=self.auto_install_browser
        )
        if not ready:
            return url, ""
        try:
            from playwright.async_api import async_playwright
        except Exception:
            return url, ""

        context_kwargs: dict[str, Any] = {
            "user_agent": _DEFAULT_HEADERS["User-Agent"],
            "locale": "zh-CN",
            "ignore_https_errors": True,
        }
        if self.proxy_url:
            context_kwargs["proxy"] = {"server": self.proxy_url}

        nav_timeout_ms = int(max(12.0, min(35.0, timeout)) * 1000)
        try:
            async with async_playwright() as p:
                browser = await p.chromium.launch(**launch_kwargs)
                try:
                    ctx = await browser.new_context(**context_kwargs)
                    page = await ctx.new_page()
                    try:
                        await page.goto(
                            url,
                            wait_until="domcontentloaded",
                            timeout=nav_timeout_ms,
                        )
                    except Exception:
                        pass
                    await page.wait_for_timeout(2800)
                    final_url = page.url or url
                    html = await page.content()
                    return final_url, html
                finally:
                    await browser.close()
        except Exception as exc:
            logger.debug(
                f"[链接前置解析] 通用网页无头浏览器抓取失败: {type(exc).__name__}: {exc}"
            )
            return url, ""

    @staticmethod
    def _needs_browser_retry(status: int, html: str, extracted: dict[str, Any]) -> bool:
        if status in {403, 429, 503}:
            return True
        low = (html or "")[:6000].lower()
        if any(marker in low for marker in _JS_SHELL_MARKERS):
            return True
        text_len = len(extracted.get("text") or "")
        desc_len = len(extracted.get("description") or "")
        return text_len < 60 and desc_len < 40

    async def parse(self, url: str, *, timeout: float = 25.0) -> GenericWebParseResult:
        res = GenericWebParseResult(source_url=url, final_url=url)
        if not self.proxy_url and not await is_public_http_url(url):
            res.error = "出于安全限制，不解析内网或本地地址"
            return res

        status = 0
        ctype = ""
        html = ""
        final_url = url
        fetch_error = ""

        try:
            status, ctype, final_url, html = await self._fetch_static(
                url, timeout=timeout
            )
            res.final_url = final_url
        except ValueError as exc:
            res.error = str(exc)
            return res
        except Exception as exc:
            fetch_error = f"{type(exc).__name__}: {exc}"

        if ctype and not any(k in ctype for k in ("text/", "html", "xml", "json", "xhtml")):
            res.error = f"该链接为非网页资源（{ctype.split(';', 1)[0]}），跳过正文抓取"
            return res

        extracted: dict[str, Any] = {}
        if html:
            if "text/plain" in ctype or "application/json" in ctype:
                extracted = {
                    "title": urlsplit(final_url).hostname or "纯文本内容",
                    "author": "",
                    "site_name": urlsplit(final_url).hostname or "",
                    "description": "",
                    "text": html.strip()[:8000],
                    "images": [],
                }
            else:
                extracted = await asyncio.get_running_loop().run_in_executor(
                    None, partial(_extract_html_content, html, final_url)
                )

        if self.browser_fallback and (
            fetch_error or self._needs_browser_retry(status, html, extracted)
        ):
            b_final_url, b_html = await self._fetch_with_browser(url, timeout=timeout)
            if b_html:
                b_extracted = await asyncio.get_running_loop().run_in_executor(
                    None, partial(_extract_html_content, b_html, b_final_url)
                )
                if len(b_extracted.get("text") or "") > len(extracted.get("text") or "") or (
                    b_extracted.get("title") and not extracted.get("title")
                ):
                    extracted = b_extracted
                    final_url = b_final_url
                    res.final_url = final_url
                    fetch_error = ""

        if not extracted or (
            not extracted.get("title")
            and not extracted.get("description")
            and not extracted.get("text")
        ):
            if fetch_error:
                res.error = f"网页抓取失败: {fetch_error}"
            elif status >= 400:
                res.error = f"网页请求返回 HTTP {status}，无法获取内容"
            else:
                res.error = "未能从网页中提取到有效正文内容"
            return res

        host = (urlsplit(final_url).hostname or "").strip()
        res.site_name = extracted.get("site_name") or host
        res.display_name = f"网页 · {res.site_name}" if res.site_name else "网页内容"
        res.title = extracted.get("title") or host
        res.author = extracted.get("author") or ""
        res.description = extracted.get("description") or ""
        res.images = list(extracted.get("images") or [])

        parts: list[str] = []
        if res.description and res.description not in (extracted.get("text") or "")[:300]:
            parts.append(f"摘要: {res.description}")
        if extracted.get("text"):
            parts.append(extracted["text"])
        if final_url:
            parts.append(f"来源链接: {final_url}")
        res.text = "\n\n".join(p for p in parts if p).strip()
        return res
