from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any

import aiohttp
from bs4 import BeautifulSoup
from bs4.element import Tag

from astrbot.api import logger
from astrbot.core.utils.astrbot_path import get_astrbot_data_path


@dataclass
class LofterParseResult:
    platform: str = "lofter"
    display_name: str = "LOFTER"
    title: str = ""
    author: str = ""
    text: str = ""
    images: list[str] = field(default_factory=list)
    video_url: str = ""
    video_poster: str = ""
    source_url: str = ""
    error: str = ""


class LofterParser:
    """LOFTER 帖子抓取与解析器，支持留空自动回退读取旧 lofter 插件 Cookie。"""

    URL_PATTERN = re.compile(
        r"(?:https?://)?([a-zA-Z0-9_-]+\.lofter\.com/post/[a-zA-Z0-9_-]+)",
        re.IGNORECASE,
    )

    def __init__(
        self,
        context: Any,
        cookie_override: str = "",
        *,
        fallback_legacy: bool = False,
        proxy_url: str = "",
    ):
        self.context = context
        self.cookie_override = (cookie_override or "").strip()
        self.fallback_legacy = bool(fallback_legacy)
        self.proxy_url = (proxy_url or "").strip()

    def _resolve_cookie(self) -> str:
        from .cookie_manager import normalize_cookie_input

        raw = ""
        if self.cookie_override:
            raw = self.cookie_override
        elif self.fallback_legacy:
            # 1. 尝试从已加载的 astrbot_plugin_lofter_parser 读取
            try:
                star_meta = self.context.get_registered_star("astrbot_plugin_lofter_parser")
                if star_meta and getattr(star_meta, "star_cls", None) is not None:
                    cookie = getattr(star_meta.star_cls, "lofter_cookie", "")
                    if cookie:
                        raw = str(cookie).strip()
            except Exception:
                pass

            # 2. 回退读取磁盘配置
            if not raw:
                candidate_paths = [
                    Path(get_astrbot_data_path()) / "config" / "astrbot_plugin_lofter_parser_config.json",
                    Path(__file__).resolve().parents[2] / "config" / "astrbot_plugin_lofter_parser_config.json",
                ]
                for cfg_path in candidate_paths:
                    try:
                        if cfg_path.is_file():
                            file_raw = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
                            if isinstance(file_raw, dict) and file_raw.get("lofter_cookie"):
                                raw = str(file_raw["lofter_cookie"]).strip()
                                break
                    except Exception as exc:
                        logger.debug(f"[链接前置解析] 读取旧 LOFTER Cookie 失败: {exc}")

        if not raw:
            return ""
        try:
            normalized, _, _ = normalize_cookie_input(raw)
            return normalized
        except ValueError:
            return raw

    @classmethod
    def find_url(cls, text: str) -> str:
        if not text:
            return ""
        match = cls.URL_PATTERN.search(text)
        if not match:
            return ""
        return "https://" + match.group(1)

    async def parse(self, url: str, *, timeout: float = 20.0) -> LofterParseResult:
        result = LofterParseResult(source_url=url)
        cookie = self._resolve_cookie()
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:145.0) "
                "Gecko/20100101 Firefox/145.0"
            ),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Accept-Encoding": "gzip, deflate, br",
            "Referer": "https://www.lofter.com/",
        }
        if cookie:
            headers["Cookie"] = cookie

        try:
            timeout_obj = aiohttp.ClientTimeout(total=timeout)
            async with aiohttp.ClientSession(
                headers=headers, timeout=timeout_obj
            ) as session:
                async with session.get(
                    url,
                    allow_redirects=True,
                    proxy=self.proxy_url or None,
                ) as resp:
                    if resp.status in (401, 403):
                        result.error = "LOFTER 访问受限，Cookie 可能已失效或未配置"
                        return result
                    resp.raise_for_status()
                    html = await resp.text(errors="replace")
        except (TimeoutError, aiohttp.ClientError) as exc:
            result.error = f"LOFTER 抓取失败: {type(exc).__name__}: {exc}"
            return result

        soup = await asyncio.get_running_loop().run_in_executor(
            None, partial(BeautifulSoup, html, "html.parser")
        )

        # 提取页面标题/作者信息
        if soup.title and soup.title.string:
            raw_title = soup.title.string.strip()
            if "-" in raw_title:
                parts = [p.strip() for p in raw_title.rsplit("-", 1)]
                if len(parts) == 2 and parts[0] and parts[1]:
                    result.title, result.author = parts[0], parts[1]
                else:
                    result.title = raw_title
            else:
                result.title = raw_title

        content_div = None
        for selector in (
            "div.ctc",
            "div.ct",
            "div.m-detail",
            "div.m-postdtl",
            "div.content",
            "div.text",
        ):
            candidate = soup.select_one(selector)
            if isinstance(candidate, Tag):
                content_div = candidate
                break

        if content_div is None:
            result.error = "未能在 LOFTER 页面中定位正文区域（可能是私密/登录可见或未适配主题）"
            return result

        # 提取图片
        seen_imgs: set[str] = set()
        for img in content_div.find_all("img"):
            if not isinstance(img, Tag):
                continue
            src = img.get("data-origin") or img.get("src") or img.get("data-src")
            if isinstance(src, str) and src.strip():
                clean_src = src.strip()
                if clean_src.startswith("//"):
                    clean_src = "https:" + clean_src
                clean_src = clean_src.split("?")[0]
                if clean_src.startswith(("http://", "https://")) and clean_src not in seen_imgs:
                    seen_imgs.add(clean_src)
                    result.images.append(clean_src)

        # 提取视频
        for video in content_div.find_all("video"):
            if not isinstance(video, Tag):
                continue
            v_src = video.get("src")
            if not v_src:
                source_tag = video.find("source")
                if isinstance(source_tag, Tag):
                    v_src = source_tag.get("src")
            if isinstance(v_src, str) and v_src.strip():
                clean_v = v_src.strip()
                if clean_v.startswith("//"):
                    clean_v = "https:" + clean_v
                result.video_url = clean_v
                poster = video.get("poster")
                if isinstance(poster, str) and poster.strip():
                    clean_p = poster.strip().split("?")[0]
                    if clean_p.startswith("//"):
                        clean_p = "https:" + clean_p
                    result.video_poster = clean_p
                break

        # 提取正文文本
        text = content_div.get_text(separator="\n", strip=True)
        # 折叠过多连续空行
        text = re.sub(r"\n{3,}", "\n\n", text).strip()
        result.text = text
        return result
