from __future__ import annotations

import asyncio
import json
import os
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from functools import partial
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import aiohttp
from bs4 import BeautifulSoup
from bs4.element import Tag

from astrbot.api import logger
from astrbot.core.utils.astrbot_path import get_astrbot_data_path

AO3_ORIGIN = "https://archiveofourown.org"
AO3_HOSTS = frozenset(
    {
        "archiveofourown.org",
        "www.archiveofourown.org",
        "archiveofourown.gay",
        "ao3.org",
        "www.ao3.org",
    }
)


@dataclass
class Ao3ParseResult:
    platform: str = "ao3"
    display_name: str = "AO3"
    parse_type: str = "work"  # work | series | collection
    title: str = ""
    author: str = ""
    text: str = ""
    images: list[str] = field(default_factory=list)
    source_url: str = ""
    error: str = ""


class Ao3Parser:
    """AO3 (Archive of Our Own) 作品/章节/系列抓取与解析器。

    特性：
    1. 支持官方域名（archiveofourown.org / ao3.org / archiveofourown.gay）及用户自建 AO3 镜像链接（含 /works/<id>、/chapters/<id>、/series/<id>）。
    2. 自动附加 view_adult=true 与 accepted_tos=20180523 Cookie 跳过成人内容警告与条款弹窗。
    3. 优先使用本插件配置的 AO3 Cookies（支持 JSON 与标准字符串）；留空时可自动复用同机 astrbot_plugin_ao3_mirror 已登录的持久 Cookie 池（与镜像代理/UA 保持一致）。
    """

    URL_PATTERN = re.compile(
        r"https?://[^\s<>\"'\]\)）】]+",
        re.IGNORECASE,
    )
    WORK_PATH_RE = re.compile(
        r"^/(?:collections/[^/]+/)?works/(\d+)(?:/chapters/(\d+))?",
        re.IGNORECASE,
    )
    CHAPTER_PATH_RE = re.compile(r"^/chapters/(\d+)", re.IGNORECASE)
    SERIES_PATH_RE = re.compile(r"^/series/(\d+)", re.IGNORECASE)

    _BOT_BLOCK_LOCK = asyncio.Lock()
    _LAST_BOT_BLOCK_REFRESH_TS: float = 0.0

    def __init__(
        self,
        context: Any,
        cookie_override: str = "",
        *,
        fallback_mirror_cookies: bool = True,
        proxy_url: str = "",
        cookie_saver: Callable[[str], Awaitable[None]] | None = None,
        browser_recovery_enable: bool = True,
    ):
        self.context = context
        self.cookie_override = (cookie_override or "").strip()
        self.fallback_mirror_cookies = bool(fallback_mirror_cookies)
        self.proxy_url = (proxy_url or "").strip()
        self.cookie_saver = cookie_saver
        self.browser_recovery_enable = bool(browser_recovery_enable)

    @classmethod
    def _clean_matched_url(cls, raw_url: str) -> str:
        return raw_url.rstrip(".,;:!?，。；：！？》」』\"'")

    @classmethod
    def _is_ao3_path(cls, path: str) -> str | None:
        if cls.WORK_PATH_RE.match(path) or cls.CHAPTER_PATH_RE.match(path):
            return "work"
        if cls.SERIES_PATH_RE.match(path):
            return "series"
        return None

    @classmethod
    def find_url(cls, text: str) -> tuple[str, str] | None:
        """提取 AO3 作品或系列链接，返回 (canonical_url, parse_type)。"""
        if not text:
            return None
        for match in cls.URL_PATTERN.finditer(text):
            candidate = cls._clean_matched_url(match.group(0))
            try:
                parsed = urlsplit(candidate)
            except ValueError:
                continue
            host = (parsed.hostname or "").lower()
            path = parsed.path or ""
            parse_type = cls._is_ao3_path(path)
            if not parse_type:
                continue

            # 官方域名直接命中；其他域名（如用户自己的 AO3 镜像 :7087）按标准 AO3 路径特征识别并统一回源抓取
            is_official = host in AO3_HOSTS or host.endswith(".archiveofourown.org")
            is_mirror_work = bool(
                cls.WORK_PATH_RE.match(path) or cls.SERIES_PATH_RE.match(path)
            ) and (
                parsed.port == 7087
                or "ao3" in host
                or "archive" in host
                or "/works/" in path.lower()
            )
            if not (is_official or is_mirror_work):
                continue

            query_items = [
                (k, v)
                for k, v in parse_qsl(parsed.query, keep_blank_values=True)
                if k.lower() != "view_adult"
            ]
            query_items.append(("view_adult", "true"))
            canonical = urlunsplit(
                ("https", "archiveofourown.org", path, urlencode(query_items), "")
            )
            return canonical, parse_type
        return None

    def _read_ao3_mirror_fallback(self) -> tuple[str, str, str]:
        """从本机 astrbot_plugin_ao3_mirror 读取已登录的 Cookie 池、UA 与代理（只读兜底）。"""
        cookie_pairs: dict[str, str] = {}
        user_agent = ""
        mirror_proxy = ""

        # 1. 尝试从已加载的 AO3MirrorPlugin 读取实时内存状态
        try:
            star_meta = self.context.get_registered_star("astrbot_plugin_ao3_mirror")
            star_obj = getattr(star_meta, "star_cls", None) if star_meta else None
            if star_obj is not None:
                cdict = getattr(star_obj, "cookie_dict", None)
                if isinstance(cdict, dict):
                    for k, v in cdict.items():
                        if k and v is not None:
                            cookie_pairs[str(k).strip()] = str(v).strip()
                cfg = getattr(star_obj, "config", None)
                if isinstance(cfg, dict):
                    user_agent = str(cfg.get("custom_user_agent", "") or "").strip()
                    mirror_proxy = str(cfg.get("upstream_proxy", "") or "").strip()
        except Exception:
            pass

        # 2. 回退读取持久化文件 session_cookies.json / local_override.json
        data_root = Path(get_astrbot_data_path()) / "plugin_data" / "astrbot_plugin_ao3_mirror"
        if not cookie_pairs:
            cookie_file = data_root / "session_cookies.json"
            if cookie_file.is_file():
                try:
                    raw = json.loads(cookie_file.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        for k, v in raw.items():
                            if k and v is not None:
                                cookie_pairs[str(k).strip()] = str(v).strip()
                except Exception as exc:
                    logger.debug(f"[链接前置解析] 读取 AO3 镜像会话 Cookie 失败: {exc}")

        if not user_agent or not mirror_proxy:
            override_file = data_root / "local_override.json"
            if override_file.is_file():
                try:
                    raw = json.loads(override_file.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        if not user_agent:
                            user_agent = str(raw.get("custom_user_agent", "") or "").strip()
                        if not mirror_proxy:
                            mirror_proxy = str(raw.get("upstream_proxy", "") or "").strip()
                except Exception:
                    pass

        cookie_header = "; ".join(f"{k}={v}" for k, v in cookie_pairs.items() if k and v)
        return cookie_header, user_agent, mirror_proxy

    def _resolve_request_auth(self) -> tuple[str, str, str, bool]:
        """合并 Cookie（自动注入 view_adult/accepted_tos）、UA、代理及是否使用了本插件独立 Cookie。"""
        from .cookie_manager import merge_cookie_updates, normalize_cookie_input

        raw_cookie = ""
        user_agent = ""
        mirror_proxy = ""
        using_own_cookie = False

        if self.cookie_override:
            raw_cookie = self.cookie_override
            using_own_cookie = True
            if self.fallback_mirror_cookies:
                _, user_agent, mirror_proxy = self._read_ao3_mirror_fallback()
        elif self.fallback_mirror_cookies:
            raw_cookie, user_agent, mirror_proxy = self._read_ao3_mirror_fallback()

        normalized = ""
        if raw_cookie:
            try:
                normalized, _, _ = normalize_cookie_input(raw_cookie)
            except ValueError:
                normalized = raw_cookie

        cookie_header, _ = merge_cookie_updates(
            normalized,
            {
                "view_adult": "true",
                "accepted_tos": "20180523",
            },
        )
        effective_ua = user_agent or (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        )
        effective_proxy = self.proxy_url or mirror_proxy
        return cookie_header, effective_ua, effective_proxy, using_own_cookie

    @staticmethod
    def _build_browser_headers(ua: str, cookie_header: str) -> dict[str, str]:
        """构造与 AO3 镜像一致的完整浏览器请求头，降低 Cloudflare / 机器人误判率。"""
        headers: dict[str, str] = {
            "User-Agent": ua,
            "Accept": (
                "text/html,application/xhtml+xml,application/xml;q=0.9,"
                "image/avif,image/webp,image/apng,*/*;q=0.8,"
                "application/signed-exchange;v=b3;q=0.7"
            ),
            "Accept-Language": "zh-CN,zh;q=0.9,en-US;q=0.8,en;q=0.7",
            "Accept-Encoding": "gzip, deflate, br",
            "Referer": f"{AO3_ORIGIN}/",
            "Cookie": cookie_header,
            "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-User": "?1",
            "Upgrade-Insecure-Requests": "1",
        }
        chrome_match = re.search(r"Chrome/(\d+)", ua)
        if chrome_match:
            ver = chrome_match.group(1)
            headers["Sec-Ch-Ua"] = (
                f'"Google Chrome";v="{ver}", "Chromium";v="{ver}", "Not_A Brand";v="24"'
            )
            headers["Sec-Ch-Ua-Mobile"] = "?1" if "Mobile" in ua else "?0"
            if "Android" in ua:
                platform = '"Android"'
            elif "Mac OS X" in ua or "Macintosh" in ua:
                platform = '"macOS"'
            elif "Linux" in ua:
                platform = '"Linux"'
            else:
                platform = '"Windows"'
            headers["Sec-Ch-Ua-Platform"] = platform
        return headers

    @staticmethod
    def _is_ao3_bot_block_body(text: str) -> bool:
        low = (text or "").lower()
        return (
            "bot servers are currently overloaded" in low
            or "systems think you may be a robot" in low
            or ("just a moment" in low and "cloudflare" in low)
            or "cf-browser-verification" in low
            or "challenge-platform" in low
        )

    @staticmethod
    def _extract_response_cookie_updates(resp: aiohttp.ClientResponse) -> dict[str, str]:
        updates: dict[str, str] = {}
        for header_val in resp.headers.getall("Set-Cookie", []):
            sc = SimpleCookie()
            try:
                sc.load(header_val)
                for k, morsel in sc.items():
                    max_age = str(morsel.get("max-age") or "").strip()
                    if max_age in {"0", "-1"} or (
                        max_age.lstrip("-").isdigit() and int(max_age) <= 0
                    ):
                        continue
                    val = str(morsel.value or "").strip()
                    if k and val:
                        updates[k] = val
            except Exception:
                first_pair = header_val.split(";", 1)[0]
                if "=" in first_pair and "max-age=0" not in header_val.lower():
                    k, v = first_pair.split("=", 1)
                    k, v = k.strip(), v.strip()
                    if k and v:
                        updates[k] = v
        return updates

    async def _persist_cookie_updates(
        self,
        current_cookie: str,
        updates: dict[str, str],
        *,
        using_own_cookie: bool,
    ) -> str:
        from .cookie_manager import merge_cookie_updates

        if not updates:
            return current_cookie
        merged, changed = merge_cookie_updates(current_cookie, updates)
        if not changed:
            return merged
        if using_own_cookie and self.cookie_saver is not None:
            try:
                await self.cookie_saver(merged)
            except Exception as exc:
                logger.debug(f"[链接前置解析] 回写 AO3 会话 Cookie 失败: {exc}")
        elif not using_own_cookie:
            try:
                star_meta = self.context.get_registered_star("astrbot_plugin_ao3_mirror")
                star_obj = getattr(star_meta, "star_cls", None) if star_meta else None
                cdict = getattr(star_obj, "cookie_dict", None) if star_obj is not None else None
                if isinstance(cdict, dict):
                    dirty = False
                    for k, v in updates.items():
                        if k and v and cdict.get(k) != v:
                            cdict[k] = v
                            dirty = True
                    if dirty:
                        save_fn = getattr(star_obj, "_save_persisted_cookies", None)
                        if callable(save_fn):
                            save_fn()
            except Exception as exc:
                logger.debug(f"[链接前置解析] 同步 AO3 镜像会话 Cookie 失败: {exc}")
        return merged

    async def _browser_fetch_or_refresh(
        self,
        target_url: str,
        cookie_header: str,
        *,
        ua: str,
        proxy_url: str,
        timeout: float,
        using_own_cookie: bool,
    ) -> tuple[bool, str, str, str]:
        """当遇到 Cloudflare 或 AO3 防机器人拦截时，优先尝试复用 AO3 镜像恢复，或用 Playwright 无头浏览器过检并直取页面/刷新 Cookie。

        返回: (recovered, new_cookie_header, final_url, html_body)
        """
        if not self.browser_recovery_enable:
            return False, cookie_header, target_url, ""

        async with self._BOT_BLOCK_LOCK:
            now = time.monotonic()
            # 1. 若正在复用 AO3 镜像会话且镜像提供恢复能力，优先触发镜像的浏览器刷新
            if not using_own_cookie and now - self._LAST_BOT_BLOCK_REFRESH_TS >= 15.0:
                try:
                    star_meta = self.context.get_registered_star("astrbot_plugin_ao3_mirror")
                    star_obj = getattr(star_meta, "star_cls", None) if star_meta else None
                    recover_fn = getattr(star_obj, "_recover_from_bot_block", None)
                    if callable(recover_fn):
                        ok = await recover_fn()
                        if ok:
                            self._LAST_BOT_BLOCK_REFRESH_TS = time.monotonic()
                            refreshed_cookie, _, _, _ = self._resolve_request_auth()
                            if refreshed_cookie:
                                logger.info("[链接前置解析] 已借用 AO3 镜像无头浏览器刷新会话 Cookie")
                                return True, refreshed_cookie, target_url, ""
                except Exception as exc:
                    logger.debug(f"[链接前置解析] 借用 AO3 镜像恢复会话失败: {exc}")

            # 2. 直接使用本机 Playwright 无头浏览器访问目标链接，既可直出正文又能吸收最新 Cookie/cf_clearance
            if now - self._LAST_BOT_BLOCK_REFRESH_TS < 15.0:
                return False, cookie_header, target_url, ""
            self._LAST_BOT_BLOCK_REFRESH_TS = now

            try:
                from playwright.async_api import async_playwright
            except Exception:
                return False, cookie_header, target_url, ""

            browsers_dir = "/AstrBot/data/plugin_data/astrbot_plugin_browser/browsers"
            if os.path.isdir(browsers_dir) and not os.environ.get("PLAYWRIGHT_BROWSERS_PATH"):
                os.environ["PLAYWRIGHT_BROWSERS_PATH"] = browsers_dir

            from .cookie_manager import parse_cookie_pairs

            pw_cookies = [
                {
                    "name": k,
                    "value": v,
                    "domain": ".archiveofourown.org",
                    "path": "/",
                }
                for k, v in parse_cookie_pairs(cookie_header)
                if k and v
            ]
            context_kwargs: dict[str, Any] = {
                "user_agent": ua,
                "locale": "zh-CN",
                "ignore_https_errors": True,
            }
            if proxy_url:
                context_kwargs["proxy"] = {"server": proxy_url}

            html_body = ""
            final_url = target_url
            updates: dict[str, str] = {}
            try:
                async with async_playwright() as p:
                    browser = await p.chromium.launch(
                        headless=True,
                        args=[
                            "--no-sandbox",
                            "--disable-setuid-sandbox",
                            "--disable-dev-shm-usage",
                            "--disable-blink-features=AutomationControlled",
                        ],
                    )
                    try:
                        context = await browser.new_context(**context_kwargs)
                        if pw_cookies:
                            await context.add_cookies(pw_cookies)
                        page = await context.new_page()
                        nav_timeout_ms = int(max(12.0, min(35.0, timeout)) * 1000)
                        try:
                            await page.goto(
                                target_url,
                                wait_until="domcontentloaded",
                                timeout=nav_timeout_ms,
                            )
                        except Exception:
                            pass
                        await page.wait_for_timeout(3500)
                        final_url = page.url or target_url
                        html_body = await page.content()
                        # 若还在 Cloudflare 质询页，额外等待一轮自动跳转
                        if self._is_ao3_bot_block_body(html_body):
                            await page.wait_for_timeout(4500)
                            final_url = page.url or target_url
                            html_body = await page.content()

                        jar_cookies = await context.cookies()
                        for item in jar_cookies:
                            cdom = str(item.get("domain") or "").lstrip(".").lower()
                            if (
                                cdom
                                and cdom != "archiveofourown.org"
                                and not cdom.endswith(".archiveofourown.org")
                            ):
                                continue
                            cname = str(item.get("name") or "").strip()
                            cval = str(item.get("value") or "").strip()
                            if cname and cval:
                                updates[cname] = cval
                    finally:
                        await browser.close()

                new_cookie = await self._persist_cookie_updates(
                    cookie_header, updates, using_own_cookie=using_own_cookie
                )
                got_clean_page = bool(html_body) and not self._is_ao3_bot_block_body(html_body)
                logger.info(
                    f"[链接前置解析] AO3 无头浏览器恢复完成 | 页面可用: {got_clean_page} | 捕获 Cookie 字段: {len(updates)}"
                )
                return (
                    got_clean_page or bool(updates),
                    new_cookie,
                    final_url,
                    html_body if got_clean_page else "",
                )
            except Exception as exc:
                logger.debug(f"[链接前置解析] AO3 无头浏览器恢复失败: {type(exc).__name__}: {exc}")
                return False, cookie_header, target_url, ""

    async def parse(
        self,
        url: str,
        *,
        parse_type: str = "work",
        timeout: float = 25.0,
    ) -> Ao3ParseResult:
        result = Ao3ParseResult(source_url=url, parse_type=parse_type)
        cookie_header, ua, proxy_url, using_own_cookie = self._resolve_request_auth()

        status = 0
        final_url = url
        html = ""
        recovered_once = False
        browser_direct_ok = False

        try:
            timeout_obj = aiohttp.ClientTimeout(total=timeout)
            async with aiohttp.ClientSession(timeout=timeout_obj) as session:
                for attempt in range(3):
                    headers = self._build_browser_headers(ua, cookie_header)
                    async with session.get(
                        url,
                        headers=headers,
                        allow_redirects=True,
                        proxy=proxy_url or None,
                    ) as resp:
                        status = resp.status
                        final_url = str(resp.url)
                        html = await resp.text(errors="replace")
                        resp_updates = self._extract_response_cookie_updates(resp)
                        if resp_updates:
                            cookie_header = await self._persist_cookie_updates(
                                cookie_header,
                                resp_updates,
                                using_own_cookie=using_own_cookie,
                            )

                        is_bot_block = self._is_ao3_bot_block_body(html)
                        if (status in (403, 429, 503) or is_bot_block) and attempt < 2:
                            if is_bot_block and not recovered_once:
                                recovered_once = True
                                logger.warning(
                                    f"[链接前置解析] AO3 触发防机器人/Cloudflare 拦截 (HTTP {status})，尝试无头浏览器刷新恢复"
                                )
                                (
                                    ok,
                                    new_cookie,
                                    b_final_url,
                                    b_html,
                                ) = await self._browser_fetch_or_refresh(
                                    url,
                                    cookie_header,
                                    ua=ua,
                                    proxy_url=proxy_url,
                                    timeout=timeout,
                                    using_own_cookie=using_own_cookie,
                                )
                                cookie_header = new_cookie
                                if ok and b_html:
                                    status = 200
                                    final_url = b_final_url
                                    html = b_html
                                    browser_direct_ok = True
                                    break
                            try:
                                retry_after = float(resp.headers.get("Retry-After", "2.0"))
                            except Exception:
                                retry_after = 2.0
                            await asyncio.sleep(min(max(retry_after, 1.5), 4.0))
                            continue
                        break
        except (TimeoutError, aiohttp.ClientError) as exc:
            result.error = f"AO3 抓取失败: {type(exc).__name__}: {exc}"
            return result

        if not browser_direct_ok:
            if status == 404:
                result.error = "AO3 作品不存在或已被删除（404）"
                return result
            if status == 429:
                result.error = "AO3 访问频率受限（429），已尝试自动退避重试，请稍后再试"
                return result
            if status in (401, 403, 503) or self._is_ao3_bot_block_body(html):
                if self._is_ao3_bot_block_body(html):
                    result.error = (
                        "AO3 触发了防机器人 / Cloudflare 校验（已尝试自动刷新恢复），请稍后再试或更新 AO3 Cookies"
                    )
                else:
                    result.error = "AO3 访问受限（403），请检查 AO3 Cookies 配置"
                return result
            if status >= 400:
                result.error = f"AO3 返回异常状态码 HTTP {status}"
                return result

        if "/users/login" in final_url or "restricted=true" in final_url:
            result.error = "该 AO3 作品仅限登录用户查看（蓝锁），请在设置面板配置 AO3 Cookies 或先在 AO3 镜像登录"
            return result

        soup = await asyncio.get_running_loop().run_in_executor(
            None, partial(BeautifulSoup, html, "html.parser")
        )

        # 检查是否仍是蓝锁登录提示页
        flash_notice = soup.select_one("div.flash.notice, div.flash.error")
        if isinstance(flash_notice, Tag):
            notice_text = flash_notice.get_text(" ", strip=True)
            if "only available to registered users" in notice_text.lower():
                result.error = "该 AO3 作品为蓝锁（仅注册用户可见），请先配置有效 AO3 Cookies"
                return result

        if parse_type == "series" or "/series/" in final_url:
            result.parse_type = "series"
            return self._parse_series_soup(soup, result)
        result.parse_type = "work"
        return self._parse_work_soup(soup, result)

    @staticmethod
    def _clean_text(node: Tag | None) -> str:
        if node is None:
            return ""
        text = node.get_text(" ", strip=True)
        return re.sub(r"\s+", " ", text).strip()

    @staticmethod
    def _extract_dd_tags(meta_dl: Tag | None, css_class: str, limit: int = 12) -> list[str]:
        if meta_dl is None:
            return []
        dd = meta_dl.select_one(f"dd.{css_class}")
        if not isinstance(dd, Tag):
            return []
        tags = [
            a.get_text(strip=True)
            for a in dd.select("a.tag")
            if isinstance(a, Tag) and a.get_text(strip=True)
        ]
        if not tags:
            raw = dd.get_text(" ", strip=True)
            if raw:
                tags = [raw]
        return tags[:limit]

    @staticmethod
    def _extract_paragraphs(container: Tag | None) -> list[str]:
        if container is None:
            return []
        # 移除 AO3 屏幕阅读器隐藏标题（如 "Chapter Text"、"Work Text"）
        for hidden in container.select("h3.landmark, .landmark.heading"):
            hidden.decompose()

        lines: list[str] = []
        blocks = container.find_all(["p", "blockquote", "h1", "h2", "h3", "h4", "li"])
        if blocks:
            for blk in blocks:
                if not isinstance(blk, Tag):
                    continue
                if blk.find_parent("blockquote") and blk.name == "p":
                    continue
                txt = blk.get_text("\n", strip=True)
                txt = re.sub(r"[ \t]+", " ", txt).strip()
                if txt:
                    lines.append(txt)
        else:
            raw = container.get_text("\n", strip=True)
            for line in raw.splitlines():
                cleaned = line.strip()
                if cleaned:
                    lines.append(cleaned)
        return lines

    def _parse_work_soup(self, soup: BeautifulSoup, result: Ao3ParseResult) -> Ao3ParseResult:
        # 标题与作者
        title_node = soup.select_one("h2.title.heading, div.preface h2.title")
        result.title = self._clean_text(title_node)
        if not result.title and soup.title and soup.title.string:
            result.title = soup.title.string.split(" - ")[0].strip()

        author_nodes = soup.select("h3.byline.heading a[rel='author'], div.preface h3.byline a")
        authors = [a.get_text(strip=True) for a in author_nodes if isinstance(a, Tag) and a.get_text(strip=True)]
        if authors:
            result.author = ", ".join(dict.fromkeys(authors))
        else:
            byline = soup.select_one("h3.byline.heading")
            result.author = self._clean_text(byline)

        lines: list[str] = []
        meta_dl = soup.select_one("dl.work.meta.group")
        if isinstance(meta_dl, Tag):
            field_specs = (
                ("分级", "rating"),
                ("警告", "warning"),
                ("性向", "category"),
                ("原作/Fandom", "fandom"),
                ("CP/关系", "relationship"),
                ("角色", "character"),
                ("标签", "freeform"),
            )
            for label, css_cls in field_specs:
                vals = self._extract_dd_tags(meta_dl, css_cls, limit=15 if css_cls == "freeform" else 8)
                if vals:
                    lines.append(f"{label}: {', '.join(vals)}")

            # 统计信息（语言、字数、章节、热度）
            stats_parts: list[str] = []
            lang = self._clean_text(meta_dl.select_one("dd.language"))
            if lang:
                stats_parts.append(f"语言: {lang}")
            words = self._clean_text(meta_dl.select_one("dd.words"))
            if words:
                stats_parts.append(f"字数: {words}")
            chapters = self._clean_text(meta_dl.select_one("dd.chapters"))
            if chapters:
                stats_parts.append(f"章节: {chapters}")
            kudos = self._clean_text(meta_dl.select_one("dd.kudos"))
            if kudos:
                stats_parts.append(f"Kudos: {kudos}")
            bookmarks = self._clean_text(meta_dl.select_one("dd.bookmarks"))
            if bookmarks:
                stats_parts.append(f"收藏: {bookmarks}")
            hits = self._clean_text(meta_dl.select_one("dd.hits"))
            if hits:
                stats_parts.append(f"点击: {hits}")
            if stats_parts:
                lines.append("信息: " + " | ".join(stats_parts))

        # 简介
        summary_box = soup.select_one("div.summary.module blockquote.userstuff")
        summary_lines = self._extract_paragraphs(summary_box)
        if summary_lines:
            lines.append("简介:\n" + "\n".join(summary_lines))

        # 章节标题与正文
        chapters_container = soup.select_one("div#chapters")
        if isinstance(chapters_container, Tag):
            chap_title = self._clean_text(
                chapters_container.select_one("div.chapter.preface h3.title")
            )
            if chap_title:
                lines.append(f"章节标题: {chap_title}")

            # 收集正文里的内嵌插图
            seen_imgs: set[str] = set()
            for img in chapters_container.select("div.userstuff img"):
                if not isinstance(img, Tag):
                    continue
                src = str(img.get("src") or "").strip()
                if src.startswith("//"):
                    src = "https:" + src
                if src.startswith(("http://", "https://")) and src not in seen_imgs:
                    seen_imgs.add(src)
                    result.images.append(src)

            body_blocks = chapters_container.select("div.userstuff")
            body_lines: list[str] = []
            for blk in body_blocks:
                # 跳过章节备注里的 blockquote（notes 会放在 preface 里）
                if blk.find_parent(class_="notes") or blk.find_parent(class_="summary"):
                    continue
                body_lines.extend(self._extract_paragraphs(blk))
            if body_lines:
                lines.append("正文内容:\n" + "\n\n".join(body_lines))

        if not lines and not result.title:
            result.error = "未能从 AO3 页面中提取到作品内容（页面结构异常或需要登录）"
            return result

        result.text = "\n\n".join(lines).strip()
        return result

    def _parse_series_soup(self, soup: BeautifulSoup, result: Ao3ParseResult) -> Ao3ParseResult:
        title_node = soup.select_one("div#main h2.heading")
        result.title = self._clean_text(title_node)

        authors = [
            a.get_text(strip=True)
            for a in soup.select("dl.series.meta.group a[rel='author']")
            if isinstance(a, Tag) and a.get_text(strip=True)
        ]
        if authors:
            result.author = ", ".join(dict.fromkeys(authors))

        lines: list[str] = []
        meta_dl = soup.select_one("dl.series.meta.group")
        if isinstance(meta_dl, Tag):
            desc = meta_dl.select_one("dd blockquote.userstuff")
            desc_lines = self._extract_paragraphs(desc)
            if desc_lines:
                lines.append("系列简介:\n" + "\n".join(desc_lines))
            stats = self._clean_text(meta_dl.select_one("dd.stats"))
            if stats:
                lines.append(f"统计: {stats}")

        work_items = soup.select("ul.series.work.index.group > li.work.blurb")
        if work_items:
            entries: list[str] = []
            for idx, li in enumerate(work_items[:15], start=1):
                w_title = self._clean_text(li.select_one("h4.heading a"))
                w_words = self._clean_text(li.select_one("dd.words"))
                w_summary = self._clean_text(li.select_one("blockquote.userstuff.summary"))
                entry = f"{idx}. {w_title}"
                if w_words:
                    entry += f"（{w_words}字）"
                if w_summary:
                    entry += f"：{w_summary[:120]}"
                entries.append(entry)
            lines.append("包含作品:\n" + "\n".join(entries))

        if not lines and not result.title:
            result.error = "未能从 AO3 系列页提取到有效信息"
            return result

        result.text = "\n\n".join(lines).strip()
        return result
