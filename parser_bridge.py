from __future__ import annotations

import asyncio
import base64
import importlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import aiohttp

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent
from astrbot.api.message_components import Json, Plain
from astrbot.core.utils.astrbot_path import get_astrbot_data_path

from .ao3_parser import Ao3Parser
from .generic_web_parser import GenericWebParser
from .lofter_parser import LofterParser
from .music_parser import MusicParser
from .settings_service import (
    PLATFORM_BY_KEY,
    LinkContextSettingsService,
    ParserRuntimeConfigView,
)
from .url_expander import expand_short_urls_in_text
from .video_analyzer import VideoAnalyzer

MUSIC_PLATFORM_KEYS = (
    "netease_music",
    "qq_music",
    "apple_music",
    "spotify",
    "kuwo_music",
    "kugou_music",
)


@dataclass
class UnifiedParseOutput:
    platform: str
    display_name: str
    title: str = ""
    author: str = ""
    text_lines: list[str] = field(default_factory=list)
    image_refs: list[str] = field(default_factory=list)
    cover_refs: list[str] = field(default_factory=list)
    video_url: str = ""
    video_headers: dict[str, str] = field(default_factory=dict)
    video_description: str = ""
    video_error: str = ""
    error: str = ""
    cleanup_callback: Any = None


class _EffectiveRuntimeConfigView:
    """在开启“空项回退旧插件 Cookie”时，仅对留空的 Cookie 做只读兜底。"""

    def __init__(
        self,
        primary: ParserRuntimeConfigView,
        legacy_cookies: dict[str, str],
        allow_fallback: bool,
    ):
        self._primary = primary
        self._legacy_cookies = legacy_cookies
        self._allow_fallback = allow_fallback

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except KeyError:
            return default

    def __getitem__(self, key: str) -> Any:
        if key == "cookies":
            from .cookie_manager import normalize_cookie_input

            own = self._primary.get("cookies")
            merged = dict(own) if isinstance(own, dict) else {}
            if self._allow_fallback:
                for ck, cv in self._legacy_cookies.items():
                    if not str(merged.get(ck, "") or "").strip() and cv:
                        merged[ck] = cv
            for ck, cv in list(merged.items()):
                if isinstance(cv, str) and cv.strip() and cv.lstrip()[:1] in "[{":
                    try:
                        norm, _, _ = normalize_cookie_input(cv)
                        merged[ck] = norm
                    except ValueError:
                        pass
            return merged
        return self._primary[key]

    def __contains__(self, key: object) -> bool:
        return key in self._primary

    def __iter__(self):
        return iter(self._primary)

    def __len__(self) -> int:
        return len(self._primary)


class MultiPlatformBridge:
    """独立驱动多平台解析实现 + LOFTER 解析器 + 视频理解 + 独立扫码登录服务。"""

    def __init__(
        self,
        context: Any,
        settings_service: LinkContextSettingsService,
        runtime_config: ParserRuntimeConfigView,
        video_analyzer: VideoAnalyzer,
    ):
        self.context = context
        self.settings = settings_service
        self.runtime_config = runtime_config
        self.video_analyzer = video_analyzer
        self._mp_module_loaded = False
        self._mp_api: dict[str, Any] = {}
        self._parsers_cache: dict[str, Any] | None = None
        self._auth_service: Any | None = None
        self._legacy_cookies_cache: dict[str, str] | None = None

    def _ensure_multi_parser_imports(self) -> bool:
        if self._mp_module_loaded:
            return bool(self._mp_api)
        self._mp_module_loaded = True
        try:
            from .vendor_multi_parser.core import contracts as contracts_mod
            from .vendor_multi_parser.core import http as http_mod
            from .vendor_multi_parser.core import media as media_mod
            from .vendor_multi_parser.platforms import registry as reg_mod
            from .vendor_multi_parser.services import message_context as msg_ctx
            from .vendor_multi_parser.services.authentication import service as auth_mod
            from .vendor_multi_parser.services.composition import configuration as comp_cfg

            self._mp_api = {
                "extract_context": msg_ctx.extract_context,
                "context_from_segments": msg_ctx.context_from_segments,
                "quoted_message": msg_ctx.quoted_message,
                "build_parsers": comp_cfg.build_parsers,
                "enabled_parsers": comp_cfg.enabled_parsers,
                "AuthenticationService": auth_mod.AuthenticationService,
                "TemporaryFileRegistry": media_mod.TemporaryFileRegistry,
                "cleanup_temporary_files": media_mod.cleanup_temporary_files,
                "PLATFORM_REGISTRY": reg_mod.PLATFORM_REGISTRY,
                "ParseContext": contracts_mod.ParseContext,
                "http_client_proxy_options": http_mod.http_client_proxy_options,
            }
            return True
        except Exception as exc:
            logger.warning(
                f"[链接前置解析] 无法导入内置多平台解析模块，将仅启用独立解析器: {exc}"
            )
            self._mp_api = {}
            return False

    def _build_effective_config(self) -> Any:
        return self.runtime_config

    def invalidate_parsers(self) -> None:
        """配置发生热更新时重建解析器视图。"""
        self._parsers_cache = None

    def get_auth_service(self) -> Any | None:
        """返回绑定到本插件独立配置的扫码登录服务（写入本插件自己的 cookies）。"""
        if not self._ensure_multi_parser_imports():
            return None
        if self._auth_service is None:
            auth_cls = self._mp_api["AuthenticationService"]
            self._auth_service = auth_cls(self.runtime_config)
        return self._auth_service

    async def close(self) -> None:
        if self._auth_service is not None:
            try:
                await self._auth_service.close()
            except Exception:
                pass

    def _get_enabled_multi_parsers(self) -> tuple[list[Any], Any]:
        if not self._ensure_multi_parser_imports():
            return [], self.runtime_config
        eff_cfg = self._build_effective_config()
        if self._parsers_cache is None:
            try:
                self._parsers_cache = self._mp_api["build_parsers"](eff_cfg)
            except Exception as exc:
                logger.warning(f"[链接前置解析] 初始化独立多平台解析器失败: {exc}")
                return [], eff_cfg
        parsers = self._mp_api["enabled_parsers"](eff_cfg, self._parsers_cache)
        return list(parsers), eff_cfg

    def _get_lofter_parser(self) -> LofterParser:
        proxy_url = ""
        if self.settings.platform_proxy_enabled("lofter"):
            proxy_url = str(
                self.settings.get_section_value("network", "proxy_url", "") or ""
            ).strip()
        return LofterParser(
            self.context,
            cookie_override=self.settings.get_cookie("lofter"),
            fallback_legacy=False,
            proxy_url=proxy_url,
        )

    def _get_ao3_parser(self) -> Ao3Parser:
        proxy_url = ""
        if self.settings.platform_proxy_enabled("ao3"):
            proxy_url = str(
                self.settings.get_section_value("network", "proxy_url", "") or ""
            ).strip()
        browser_recovery = bool(
            self.settings.get_section_value(
                "network", "cookie_keepalive_browser_enable", True
            )
        )
        auto_install = bool(
            self.settings.get_section_value("network", "auto_install_browser", True)
        )
        return Ao3Parser(
            self.context,
            cookie_override=self.settings.get_cookie("ao3"),
            proxy_url=proxy_url,
            cookie_saver=lambda ck: self.settings.set_cookie_internal("ao3", ck),
            browser_recovery_enable=browser_recovery,
            auto_install_browser=auto_install,
        )

    def _get_generic_web_parser(self) -> GenericWebParser:
        proxy_url = ""
        if self.settings.platform_proxy_enabled("generic_web"):
            proxy_url = str(
                self.settings.get_section_value("network", "proxy_url", "") or ""
            ).strip()
        browser_fallback = bool(
            self.settings.get_section_value(
                "network", "cookie_keepalive_browser_enable", True
            )
        )
        auto_install = bool(
            self.settings.get_section_value("network", "auto_install_browser", True)
        )
        return GenericWebParser(
            proxy_url=proxy_url,
            browser_fallback=browser_fallback,
            auto_install_browser=auto_install,
        )

    def _get_music_parser(self) -> MusicParser:
        global_proxy = str(
            self.settings.get_section_value("network", "proxy_url", "") or ""
        ).strip()
        cookies: dict[str, str] = {}
        proxies: dict[str, str] = {}
        for pkey in MUSIC_PLATFORM_KEYS:
            ck = self.settings.get_cookie(pkey)
            if ck:
                cookies[pkey] = ck
            if global_proxy and self.settings.platform_proxy_enabled(pkey):
                proxies[pkey] = global_proxy
        return MusicParser(cookies=cookies, proxies=proxies)

    def extract_parse_context(self, event: AstrMessageEvent) -> tuple[Any | None, str]:
        """提取当前消息的 ParseContext 以及纯文本（含卡片 URL）。"""
        music_card_urls = MusicParser.extract_music_card_urls(event)
        if self._ensure_multi_parser_imports():
            ctx = self._mp_api["extract_context"](event)
            combined = ctx.combined_text
            if music_card_urls:
                extra = "\n".join(u for u in music_card_urls if u not in combined)
                if extra:
                    combined = f"{combined}\n{extra}".strip() if combined else extra
                    parse_ctx_cls = self._mp_api["ParseContext"]
                    ctx = parse_ctx_cls(
                        text=combined,
                        json_urls=list(getattr(ctx, "json_urls", []) or []),
                        json_previews=list(getattr(ctx, "json_previews", []) or []),
                        json_titles=list(getattr(ctx, "json_titles", []) or []),
                        json_metadata=list(getattr(ctx, "json_metadata", []) or []),
                    )
            return ctx, combined
        text_parts = [event.message_str or ""]
        for seg in event.get_messages() or []:
            if isinstance(seg, Plain) and seg.text:
                text_parts.append(seg.text)
            elif isinstance(seg, Json) and seg.data:
                text_parts.append(str(seg.data))
        text_parts.extend(music_card_urls)
        return None, "\n".join(p for p in text_parts if p).strip()

    async def extract_reply_parse_context(
        self, event: AstrMessageEvent
    ) -> tuple[Any | None, str]:
        """当消息引用了包含链接/卡片的消息时，提取被引用消息的 ParseContext。"""
        if not self._ensure_multi_parser_imports():
            return None, ""
        reply = self._mp_api["quoted_message"](event)
        if reply is None:
            return None, ""
        reply_chain = reply.chain or []
        ctx = self._mp_api["context_from_segments"](
            reply_chain, reply.message_str or reply.text or ""
        )
        combined = ctx.combined_text
        # 补充提取被引用消息里的 QQ 音乐卡片 URL
        extra_music_urls: list[str] = []
        for seg in reply_chain:
            if seg.__class__.__name__ == "Json" and getattr(seg, "data", None):
                try:
                    payload = json.loads(seg.data) if isinstance(seg.data, str) else seg.data
                    music_meta = (payload.get("meta") or {}).get("music") if isinstance(payload, dict) else None
                    if isinstance(music_meta, dict):
                        for k in ("jumpUrl", "musicUrl"):
                            v = str(music_meta.get(k) or "").strip()
                            if v.startswith(("http://", "https://")) and v not in combined:
                                extra_music_urls.append(v)
                except Exception:
                    pass
        if extra_music_urls:
            combined = f"{combined}\n" + "\n".join(extra_music_urls) if combined else "\n".join(extra_music_urls)
        if combined:
            return ctx, combined.strip()

        if event.get_platform_name() == "aiocqhttp" and getattr(reply, "id", None):
            try:
                bot = getattr(event, "bot", None)
                call = getattr(bot, "call_action", None) or getattr(
                    bot, "call_api", None
                )
                if callable(call):
                    raw = await call("get_msg", message_id=int(reply.id))
                    if isinstance(raw, dict):
                        payload = raw.get("data", raw)
                        if isinstance(payload, dict):
                            raw_segs = payload.get("message") or []
                            ctx = self._mp_api["context_from_segments"](raw_segs)
                            r_combined = ctx.combined_text
                            for seg in raw_segs:
                                if isinstance(seg, dict) and seg.get("type") == "json":
                                    jdata = (seg.get("data") or {}).get("data")
                                    try:
                                        jp = json.loads(jdata) if isinstance(jdata, str) else jdata
                                        mm = (jp.get("meta") or {}).get("music") if isinstance(jp, dict) else None
                                        if isinstance(mm, dict):
                                            for k in ("jumpUrl", "musicUrl"):
                                                v = str(mm.get(k) or "").strip()
                                                if v.startswith(("http://", "https://")) and v not in r_combined:
                                                    r_combined = f"{r_combined}\n{v}".strip() if r_combined else v
                                    except Exception:
                                        pass
                            return ctx, r_combined
            except Exception as exc:
                logger.debug(f"[链接前置解析] 获取引用消息详情失败: {exc}")
        return None, ""

    async def find_matching_target(
        self,
        event: AstrMessageEvent,
        *,
        allow_reply_quote: bool = True,
    ) -> tuple[str, Any, Any, Any] | None:
        """快速检测事件（或其一级引用）是否命中本插件已启用平台的可解析链接/卡片。"""
        candidates: list[tuple[Any | None, str]] = [self.extract_parse_context(event)]
        if allow_reply_quote:
            first_ctx, first_text = candidates[0]
            lower_first = (first_text or "").lower()
            has_json_card = bool(first_ctx and getattr(first_ctx, "json_urls", None))
            if (
                not has_json_card
                and (
                    not lower_first
                    or (
                        "http" not in lower_first
                        and "bv" not in lower_first
                        and "av" not in lower_first
                        and "lofter" not in lower_first
                    )
                )
            ):
                reply_ctx, reply_text = await self.extract_reply_parse_context(event)
                if reply_text:
                    candidates.append((reply_ctx, reply_text))

        enable_lofter = self.settings.platform_enabled("lofter")
        enable_ao3 = self.settings.platform_enabled("ao3")
        enable_generic_web = self.settings.platform_enabled("generic_web")
        enabled_music = {
            pkey for pkey in MUSIC_PLATFORM_KEYS if self.settings.platform_enabled(pkey)
        }

        async def _try_match_platforms(
            cur_ctx: Any | None, cur_text: str
        ) -> tuple[str, Any, Any, Any] | None:
            # 1. 检测 LOFTER
            if enable_lofter:
                lofter_url = LofterParser.find_url(cur_text)
                if lofter_url:
                    return ("lofter", lofter_url, cur_ctx, self.runtime_config)

            # 2. 检测 AO3（含官方域名与自建镜像链接）
            if enable_ao3:
                ao3_hit = Ao3Parser.find_url(cur_text)
                if ao3_hit:
                    return ("ao3", ao3_hit, cur_ctx, self.runtime_config)

            # 3. 检测音乐平台（网易云 / QQ音乐 / Apple Music / Spotify / 酷我 / 酷狗）
            if enabled_music:
                music_hit = MusicParser.find_url(
                    cur_text, enabled_platforms=enabled_music
                )
                if music_hit:
                    return ("music", music_hit, cur_ctx, self.runtime_config)

            # 4. 检测本插件独立启用的内置多平台解析器
            if cur_ctx is not None:
                parsers, eff_cfg = self._get_enabled_multi_parsers()
                for parser in parsers:
                    try:
                        if await parser.match(cur_ctx):
                            return ("multi_parser", parser, cur_ctx, eff_cfg)
                    except Exception as exc:
                        logger.debug(
                            f"[链接前置解析] 平台 {getattr(parser, 'name', '?')} 匹配检查异常: {exc}"
                        )
            return None

        for ctx, combined_text in candidates:
            if not combined_text:
                continue

            hit = await _try_match_platforms(ctx, combined_text)
            if hit is not None:
                return hit

            # 5. 若首轮未命中，自动展开短链 / 跳转链后再尝试各专用平台（适配任意短链、第三方短链或跨平台跳转）
            proxy_url = str(
                self.settings.get_section_value("network", "proxy_url", "") or ""
            ).strip()
            expanded_urls = await expand_short_urls_in_text(
                combined_text, proxy_url=proxy_url
            )
            effective_text = combined_text
            effective_ctx = ctx
            if expanded_urls:
                effective_text = f"{combined_text}\n" + "\n".join(expanded_urls)
                if ctx is not None and self._ensure_multi_parser_imports():
                    parse_ctx_cls = self._mp_api["ParseContext"]
                    effective_ctx = parse_ctx_cls(
                        text=effective_text,
                        json_urls=list(getattr(ctx, "json_urls", []) or []),
                        json_previews=list(getattr(ctx, "json_previews", []) or []),
                        json_titles=list(getattr(ctx, "json_titles", []) or []),
                        json_metadata=list(getattr(ctx, "json_metadata", []) or []),
                    )
                hit = await _try_match_platforms(effective_ctx, effective_text)
                if hit is not None:
                    return hit

            # 6. 非已知平台链接：直接回退通用网页抓取（优先抓取展开后的落地地址）
            if enable_generic_web:
                target_web_url = (
                    GenericWebParser.find_url("\n".join(expanded_urls))
                    if expanded_urls
                    else ""
                ) or GenericWebParser.find_url(effective_text)
                if target_web_url:
                    return ("generic_web", target_web_url, effective_ctx, self.runtime_config)
        return None

    async def execute_parse(
        self,
        match_info: tuple[str, Any, Any, Any],
        *,
        max_images: int = 6,
        inject_images: bool = True,
        include_video_cover_when_analyzed: bool = False,
    ) -> UnifiedParseOutput:
        kind, target, ctx, eff_cfg = match_info

        if kind == "lofter":
            return await self._execute_lofter(
                target,
                max_images=max_images,
                inject_images=inject_images,
                include_video_cover_when_analyzed=include_video_cover_when_analyzed,
            )
        if kind == "ao3":
            ao3_url, ao3_type = target
            return await self._execute_ao3(
                ao3_url,
                parse_type=ao3_type,
                max_images=max_images,
                inject_images=inject_images,
            )
        if kind == "music":
            music_platform, music_url = target
            return await self._execute_music(
                music_platform,
                music_url,
                max_images=max_images,
                inject_images=inject_images,
            )
        if kind == "generic_web":
            return await self._execute_generic_web(
                target,
                max_images=max_images,
                inject_images=inject_images,
            )
        return await self._execute_multi_parser(
            target,
            ctx,
            eff_cfg,
            max_images=max_images,
            inject_images=inject_images,
            include_video_cover_when_analyzed=include_video_cover_when_analyzed,
        )

    async def _execute_generic_web(
        self,
        url: str,
        *,
        max_images: int,
        inject_images: bool,
    ) -> UnifiedParseOutput:
        timeout = float(
            self.settings.get_section_value("network", "request_timeout_seconds", 30)
            or 30
        )
        parser = self._get_generic_web_parser()
        res = await parser.parse(url, timeout=timeout)
        out = UnifiedParseOutput(
            platform="generic_web",
            display_name=res.display_name or "网页内容",
            title=res.title,
            author=res.author,
            text_lines=[res.text] if res.text else [],
            error=res.error,
        )
        if res.error:
            return out
        proxy_url = (
            str(self.settings.get_section_value("network", "proxy_url", "") or "").strip()
            if self.settings.platform_proxy_enabled("generic_web")
            else ""
        )
        if inject_images and max_images > 0 and res.images:
            out.image_refs = await self._solidify_images(
                res.images[:max_images],
                headers={"Referer": res.final_url or url},
                proxy=proxy_url or None,
            )
        return out

    async def _execute_lofter(
        self,
        url: str,
        *,
        max_images: int,
        inject_images: bool,
        include_video_cover_when_analyzed: bool,
    ) -> UnifiedParseOutput:
        timeout = float(
            self.settings.get_section_value("network", "request_timeout_seconds", 30)
            or 30
        )
        lofter = self._get_lofter_parser()
        res = await lofter.parse(url, timeout=timeout)
        out = UnifiedParseOutput(
            platform="lofter",
            display_name="LOFTER",
            title=res.title,
            author=res.author,
            text_lines=[res.text] if res.text else [],
            video_url=res.video_url,
            video_headers={"Referer": "https://www.lofter.com/"},
            error=res.error,
        )
        if res.error:
            return out

        # 按 LOFTER 细项开关决定是否保留图文或视频
        if res.video_url and not self.settings.parse_type_enabled("lofter", "video_post"):
            return UnifiedParseOutput(
                platform="lofter",
                display_name="LOFTER",
                error="LOFTER 视频帖子解析已在设置中关闭",
            )
        if not res.video_url and not self.settings.parse_type_enabled("lofter", "text_post"):
            return UnifiedParseOutput(
                platform="lofter",
                display_name="LOFTER",
                error="LOFTER 文字/图文帖子解析已在设置中关闭",
            )

        proxy_url = (
            str(self.settings.get_section_value("network", "proxy_url", "") or "").strip()
            if self.settings.platform_proxy_enabled("lofter")
            else None
        )

        if res.video_url:
            meta_hint = self._build_video_metadata_hint(out)
            v_desc, v_err = await self.video_analyzer.analyze_video_url(
                res.video_url,
                headers=out.video_headers,
                metadata_hint=meta_hint,
                proxy=proxy_url or None,
            )
            if v_desc:
                out.video_description = v_desc
            elif v_err:
                out.video_error = v_err

        if inject_images and max_images > 0:
            raw_imgs = list(res.images)
            if res.video_poster and (
                not out.video_description or include_video_cover_when_analyzed
            ):
                if res.video_poster not in raw_imgs:
                    raw_imgs.insert(0, res.video_poster)
            out.image_refs = await self._solidify_images(
                raw_imgs[:max_images],
                headers={"Referer": "https://www.lofter.com/"},
                proxy=proxy_url or None,
            )
        return out

    async def _execute_ao3(
        self,
        url: str,
        *,
        parse_type: str,
        max_images: int,
        inject_images: bool,
    ) -> UnifiedParseOutput:
        if parse_type == "series" and not self.settings.parse_type_enabled("ao3", "series"):
            return UnifiedParseOutput(
                platform="ao3",
                display_name="AO3",
                error="AO3 系列合集解析已在设置中关闭",
            )
        if parse_type != "series" and not self.settings.parse_type_enabled("ao3", "work"):
            return UnifiedParseOutput(
                platform="ao3",
                display_name="AO3",
                error="AO3 作品/章节解析已在设置中关闭",
            )

        timeout = float(
            self.settings.get_section_value("network", "request_timeout_seconds", 30)
            or 30
        )
        ao3 = self._get_ao3_parser()
        res = await ao3.parse(url, parse_type=parse_type, timeout=timeout)
        out = UnifiedParseOutput(
            platform="ao3",
            display_name="AO3",
            title=res.title,
            author=res.author,
            text_lines=[res.text] if res.text else [],
            error=res.error,
        )
        if res.error:
            return out

        proxy_url = (
            str(self.settings.get_section_value("network", "proxy_url", "") or "").strip()
            if self.settings.platform_proxy_enabled("ao3")
            else None
        )
        if inject_images and max_images > 0 and res.images:
            out.image_refs = await self._solidify_images(
                res.images[:max_images],
                headers={"Referer": "https://archiveofourown.org/"},
                proxy=proxy_url or None,
            )
        return out

    async def _execute_music(
        self,
        platform: str,
        url: str,
        *,
        max_images: int,
        inject_images: bool,
    ) -> UnifiedParseOutput:
        timeout = float(
            self.settings.get_section_value("network", "request_timeout_seconds", 30)
            or 30
        )
        parser = self._get_music_parser()
        res = await parser.parse(platform, url, timeout=timeout)
        out = UnifiedParseOutput(
            platform=res.platform,
            display_name=res.display_name,
            title=res.title,
            author=res.author,
            text_lines=[res.text] if res.text else [],
            error=res.error,
        )
        if res.error:
            return out

        if res.parse_type and not self.settings.parse_type_enabled(platform, res.parse_type):
            return UnifiedParseOutput(
                platform=res.platform,
                display_name=res.display_name,
                error=f"{res.display_name}该类型解析已在设置中关闭",
            )

        proxy_url = (
            str(self.settings.get_section_value("network", "proxy_url", "") or "").strip()
            if self.settings.platform_proxy_enabled(platform)
            else None
        )
        if inject_images and max_images > 0 and res.images:
            cover_referers = {
                "netease_music": "https://music.163.com/",
                "qq_music": "https://y.qq.com/",
                "kuwo_music": "https://m.kuwo.cn/",
                "kugou_music": "https://m.kugou.com/",
            }
            img_headers = (
                {"Referer": cover_referers[platform]} if platform in cover_referers else {}
            )
            out.image_refs = await self._solidify_images(
                res.images[:max_images],
                headers=img_headers,
                proxy=proxy_url or None,
            )
        return out

    async def _execute_multi_parser(
        self,
        parser: Any,
        ctx: Any,
        eff_cfg: Any,
        *,
        max_images: int,
        inject_images: bool,
        include_video_cover_when_analyzed: bool,
    ) -> UnifiedParseOutput:
        temp_reg = self._mp_api["TemporaryFileRegistry"]
        cleanup_fn = self._mp_api["cleanup_temporary_files"]
        meta = PLATFORM_BY_KEY.get(parser.name)
        display_name = meta.name if meta else parser.name

        mp_result = None
        try:
            mp_result = await parser.parse(ctx)
            if mp_result is None or mp_result.diagnostics.skipped:
                return UnifiedParseOutput(
                    platform=parser.name,
                    display_name=display_name,
                    error="未提取到有效内容",
                )
            if mp_result.diagnostics.error and not (
                mp_result.content.title
                or mp_result.visible_text_lines
                or mp_result.ordered_image_references
                or mp_result.media.video_url
                or mp_result.media.audio_url
            ):
                return UnifiedParseOutput(
                    platform=parser.name,
                    display_name=display_name,
                    error=mp_result.diagnostics.error,
                )

            video_headers = dict(mp_result.media.video_download_headers or {})
            if mp_result.media.video_url and not video_headers:
                default_referers = {
                    "bilibili": "https://www.bilibili.com/",
                    "douyin": "https://www.douyin.com/",
                    "redbook": "https://www.xiaohongshu.com/",
                    "weibo": "https://weibo.com/",
                    "wechat": "https://channels.weixin.qq.com/",
                    "xiaoheihe": "https://www.xiaoheihe.cn/",
                    "qzone": "https://h5.qzone.qq.com/",
                    "qqchannel": "https://pd.qq.com/",
                }
                if parser.name in default_referers:
                    video_headers["Referer"] = default_referers[parser.name]

            out = UnifiedParseOutput(
                platform=parser.name,
                display_name=display_name,
                title=mp_result.content.title or "",
                author=mp_result.content.author or "",
                text_lines=list(mp_result.visible_text_lines or []),
                video_url=mp_result.media.video_url or "",
                video_headers=video_headers,
            )

            if not out.text_lines and mp_result.content.description:
                out.text_lines.append(mp_result.content.description)
            if mp_result.media.audio_url:
                out.text_lines.append(f"音频直链: {mp_result.media.audio_url}")
            if mp_result.diagnostics.error and mp_result.diagnostics.error not in out.text_lines:
                out.text_lines.append(mp_result.diagnostics.error)

            # 视频内容理解
            if out.video_url:
                proxy_url: str | None = None
                try:
                    px_opts = self._mp_api["http_client_proxy_options"](
                        eff_cfg, parser.name
                    )
                    if isinstance(px_opts, dict) and px_opts.get("proxy"):
                        proxy_url = str(px_opts["proxy"])
                except Exception:
                    proxy_url = None

                meta_hint = self._build_video_metadata_hint(out)
                v_desc, v_err = await self.video_analyzer.analyze_video_url(
                    out.video_url,
                    headers=out.video_headers,
                    metadata_hint=meta_hint,
                    proxy=proxy_url,
                )
                if v_desc:
                    out.video_description = v_desc
                elif v_err:
                    out.video_error = v_err

            # 图片固化为 base64://
            if inject_images and max_images > 0:
                if (
                    out.video_url
                    and out.video_description
                    and not include_video_cover_when_analyzed
                ):
                    if mp_result.content.ordered_contents:
                        cover_set = set(mp_result.content.cover_urls or [])
                        candidate_refs = [
                            ref
                            for ref in mp_result.ordered_image_references
                            if ref not in cover_set
                        ]
                    else:
                        candidate_refs = [
                            ref for ref in mp_result.content.image_urls if ref
                        ]
                else:
                    candidate_refs = list(mp_result.ordered_image_references)
                    # 微博正文若有 ordered_contents 且附带视频封面，ordered_image_references 不会包含 cover_urls，这里按需补回封面
                    if (
                        mp_result.content.ordered_contents
                        and mp_result.content.cover_urls
                        and (not out.video_description or include_video_cover_when_analyzed)
                    ):
                        for cov in mp_result.content.cover_urls:
                            if cov and cov not in candidate_refs:
                                candidate_refs.insert(0, cov)

                proxy_url = None
                try:
                    px_opts = self._mp_api["http_client_proxy_options"](
                        eff_cfg, parser.name
                    )
                    if isinstance(px_opts, dict) and px_opts.get("proxy"):
                        proxy_url = str(px_opts["proxy"])
                except Exception:
                    proxy_url = None

                out.image_refs = await self._solidify_images(
                    candidate_refs[:max_images],
                    headers=dict(mp_result.media.image_download_headers or {}),
                    proxy=proxy_url,
                )
            return out
        except Exception as exc:
            logger.warning(
                f"[链接前置解析] 平台 {parser.name} 解析异常: {type(exc).__name__}: {exc}"
            )
            return UnifiedParseOutput(
                platform=parser.name,
                display_name=display_name,
                error=f"{display_name}解析失败: {exc}",
            )
        finally:
            if mp_result is not None:
                try:
                    cleanup_fn(mp_result)
                except Exception:
                    pass

    @staticmethod
    def _build_video_metadata_hint(out: UnifiedParseOutput) -> str:
        lines = [f"【{out.display_name}视频元信息】"]
        if out.title:
            lines.append(f"标题: {out.title}")
        if out.author:
            lines.append(f"作者: {out.author}")
        if out.text_lines:
            brief = "\n".join(out.text_lines)[:400]
            lines.append(f"文案/简介: {brief}")
        return "\n".join(lines) if len(lines) > 1 else ""

    async def _solidify_images(
        self,
        refs: list[str],
        *,
        headers: dict[str, str] | None = None,
        proxy: str | None = None,
        max_single_bytes: int = 12 * 1024 * 1024,
    ) -> list[str]:
        solidified: list[str] = []
        seen: set[str] = set()
        req_headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
            )
        }
        if headers:
            req_headers.update(headers)

        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=15)
        ) as session:
            for ref in refs:
                if not ref or ref in seen:
                    continue
                seen.add(ref)
                if ref.startswith("base64://"):
                    solidified.append(ref)
                    continue
                if ref.startswith("data:image/") and ";base64," in ref:
                    solidified.append("base64://" + ref.split(";base64,", 1)[1])
                    continue

                local_path = Path(ref)
                if local_path.is_file():
                    try:
                        size = local_path.stat().st_size
                        if 0 < size <= max_single_bytes:
                            data = await asyncio.to_thread(local_path.read_bytes)
                            solidified.append(
                                "base64://" + base64.b64encode(data).decode("ascii")
                            )
                    except Exception as exc:
                        logger.debug(f"[链接前置解析] 读取本地解析图失败: {exc}")
                    continue

                if ref.startswith(("http://", "https://")):
                    try:
                        async with session.get(
                            ref,
                            headers=req_headers,
                            allow_redirects=True,
                            proxy=proxy,
                        ) as resp:
                            if resp.status == 200:
                                raw = await resp.read()
                                if 0 < len(raw) <= max_single_bytes:
                                    solidified.append(
                                        "base64://"
                                        + base64.b64encode(raw).decode("ascii")
                                    )
                    except Exception as exc:
                        logger.debug(
                            f"[链接前置解析] 下载远程解析图失败 ({ref[:60]}): {exc}"
                        )
        return solidified

    @staticmethod
    def format_context_block(
        output: UnifiedParseOutput,
        *,
        prefix: str = "[链接内容解析]",
        max_text_length: int = 3500,
    ) -> str:
        header = (prefix or "[链接内容解析]").strip()
        lines: list[str] = [header, f"平台: {output.display_name}"]

        if output.error:
            lines.append(f"状态: 解析失败（{output.error}）")
            return "\n".join(lines)

        if output.title:
            lines.append(f"标题: {output.title.strip()}")
        if output.author:
            lines.append(f"作者: {output.author.strip()}")

        body = "\n".join(line.strip() for line in output.text_lines if line and line.strip())
        body = re.sub(r"(?m)^play_token=.*$\n?", "", body).strip()
        if body:
            if max_text_length > 0 and len(body) > max_text_length:
                body = body[:max_text_length].rstrip() + "……（正文过长已截断）"
            lines.append(f"正文:\n{body}")

        if output.video_description:
            lines.append(f"视频内容理解:\n{output.video_description.strip()}")
        elif output.video_url:
            if output.video_error:
                lines.append(f"视频: 已识别到视频，但视频内容理解未完成（{output.video_error}）")
            else:
                lines.append("视频: 包含视频内容")

        if output.image_refs:
            lines.append(f"配图: 已随本消息附带 {len(output.image_refs)} 张图片")

        return "\n".join(lines)
