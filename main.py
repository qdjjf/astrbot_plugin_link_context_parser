from __future__ import annotations

import asyncio
from typing import Any

from astrbot.api import AstrBotConfig, logger, web
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import At, Image, Plain, Record, Reply
from astrbot.api.provider import LLMResponse, ProviderRequest
from astrbot.api.star import Context, Star

try:
    from astrbot.core.agent.message import AudioURLPart, TextPart
except Exception:
    AudioURLPart = None  # type: ignore[assignment]
    TextPart = None  # type: ignore[assignment]

try:
    from astrbot.core.agent.run_context import ContextWrapper
except Exception:
    ContextWrapper = Any  # type: ignore[assignment]

try:
    from astrbot.core.astr_agent_runtime.context import AstrAgentContext
except Exception:
    AstrAgentContext = Any  # type: ignore[assignment]

from .cookie_manager import CookieKeepaliveManager
from .parser_bridge import MultiPlatformBridge
from .session_coordinator import DebounceSessionCoordinator
from .settings_service import (
    LinkContextSettingsService,
    ParserRuntimeConfigView,
    SettingsValidationError,
)
from .video_analyzer import VideoAnalyzer
from .voice_audio_converter import (
    VoiceDirectConverter,
    ensure_ffmpeg_binary,
    ensure_silk_decoder,
)

PLUGIN_NAME = "astrbot_plugin_link_context_parser"


class LinkContextParserPlugin(Star):
    """链接内容前置解析插件（priority=80，在消息防抖动 priority=50 之前运行）。

    特性：
    1. 独立拥有完整平台开关、平台细分解析类型、独立 Cookies、扫码登录、代理与视频理解设置。
    2. 内置 AstrBot 插件 WebUI 设置面板（views/link_parser），更改即时生效。
    3. 收到私聊消息或群聊触发回复（@ / 引用 / 唤醒）的消息时，在防抖动前解析文字、图片与视频，
       解析期间锁定同会话并暂停消息防抖动倒计时，解析完毕统一注入上下文并放行。
    """

    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.config: Any = config if config is not None else {}
        self._runtime_config = ParserRuntimeConfigView(self.config)
        self._web_settings = LinkContextSettingsService(
            self.config,
            self._runtime_config,
            read_store=self.get_kv_data,
            write_store=self.put_kv_data,
            on_changed=self._on_settings_changed,
        )

        video_cfg = self.config.get("video_analysis", {})
        if not isinstance(video_cfg, dict):
            video_cfg = {}
            self.config["video_analysis"] = video_cfg

        self.video_analyzer = VideoAnalyzer(context, video_cfg)
        self.voice_converter = VoiceDirectConverter()
        self.bridge = MultiPlatformBridge(
            context,
            self._web_settings,
            self._runtime_config,
            self.video_analyzer,
        )
        self.coordinator = DebounceSessionCoordinator(
            context,
            max_hold_seconds=self._get_session_hold_max_seconds(),
        )
        self.cookie_keepalive = CookieKeepaliveManager(self._web_settings)
        self._web_settings.bind_keepalive_status_provider(
            self.cookie_keepalive.get_status_snapshot
        )
        self._apply_runtime_fields()

        if context is not None:
            context.register_web_api(
                f"/{PLUGIN_NAME}/settings",
                self._web_settings_api,
                ["GET", "POST"],
                "读取或保存链接前置解析插件独立设置",
            )
            context.register_web_api(
                f"/{PLUGIN_NAME}/platform-login",
                self._web_platform_login_api,
                ["POST"],
                "管理链接前置解析插件的平台扫码登录",
            )
            context.register_web_api(
                f"/{PLUGIN_NAME}/cookie-keepalive",
                self._web_cookie_keepalive_api,
                ["POST"],
                "手动触发链接前置解析插件的平台 Cookie 访问保活",
            )

        logger.info(
            f"[链接前置解析] 加载完成 | 独立设置面板已注册 | 私聊: {self.private_chat_enable} "
            f"| 群聊(@/唤醒): {self.group_chat_enable} | 注入图片: {self.inject_images}(上限{self.max_images}) "
            f"| 视频理解: {self._web_settings.get_section_value('video_analysis', 'enable', True)} "
            f"| QQ语音直传LLM: {self.voice_direct_enable}({self.voice_output_format})"
        )

    async def initialize(self) -> None:
        await self._web_settings.load()
        await self._web_settings.normalize_existing_cookies()
        self._apply_runtime_fields()
        self.cookie_keepalive.start()
        if bool(
            self._web_settings.get_section_value(
                "network", "cookie_keepalive_browser_enable", True
            )
        ):
            auto_install = bool(
                self._web_settings.get_section_value(
                    "network", "auto_install_browser", True
                )
            )
            asyncio.create_task(
                self._warm_check_browser(auto_install=auto_install),
                name="link_parser_browser_check",
            )
        if self.voice_direct_enable and self.voice_auto_install_deps:
            asyncio.create_task(
                self._warm_check_voice_deps(),
                name="link_parser_voice_deps_check",
            )

    @staticmethod
    async def _warm_check_voice_deps() -> None:
        try:
            silk_ok = await ensure_silk_decoder(auto_install=True)
            ffmpeg_exe = await ensure_ffmpeg_binary(auto_install=True)
            logger.info(
                f"[链接前置解析·语音直传] 音频依赖检测完成 | silk解码: {silk_ok} | ffmpeg: {ffmpeg_exe or '未就绪'}"
            )
        except Exception as exc:
            logger.debug(f"[链接前置解析·语音直传] 启动检测音频依赖跳过: {exc}")

    @staticmethod
    async def _warm_check_browser(*, auto_install: bool) -> None:
        try:
            from .browser_manager import ensure_headless_browser, find_existing_browser

            pw_dir, exe_path = find_existing_browser()
            if pw_dir or exe_path:
                logger.info(
                    f"[链接前置解析] 已检测到本机无头浏览器: {exe_path or pw_dir}"
                )
                return
            if auto_install:
                await ensure_headless_browser(auto_install=True)
        except Exception as exc:
            logger.debug(f"[链接前置解析] 启动检测无头浏览器跳过: {exc}")

    async def terminate(self) -> None:
        self.cookie_keepalive.stop()
        await self.bridge.close()

    def _get_session_hold_max_seconds(self) -> float:
        raw = self._web_settings.get_section_value(
            "basic", "session_hold_max_seconds", 180.0
        )
        return max(30.0, float(raw or 180.0))

    def _apply_runtime_fields(self) -> None:
        s = self._web_settings
        self.enable = bool(s.get_section_value("basic", "enable", True))
        self.private_chat_enable = bool(
            s.get_section_value("basic", "private_chat_enable", True)
        )
        self.group_chat_enable = bool(
            s.get_section_value("basic", "group_chat_enable", True)
        )
        self.parse_timeout_seconds = max(
            10.0,
            float(s.get_section_value("basic", "parse_timeout_seconds", 90.0) or 90.0),
        )
        self.max_text_length = max(
            200, int(s.get_section_value("basic", "max_text_length", 3500) or 3500)
        )
        self.inject_images = bool(s.get_section_value("basic", "inject_images", True))
        self.max_images = max(
            0, int(s.get_section_value("basic", "max_images", 6) or 0)
        )
        self.include_video_cover_when_analyzed = bool(
            s.get_section_value("basic", "include_video_cover_when_analyzed", False)
        )
        self.parse_reply_quote = bool(
            s.get_section_value("basic", "parse_reply_quote", True)
        )
        self.session_hold_max_seconds = self._get_session_hold_max_seconds()
        self.inject_prefix = str(
            s.get_section_value("basic", "inject_prefix", "[链接内容解析]")
            or "[链接内容解析]"
        ).strip()

        # QQ 语音直传 LLM 运行时参数
        self.voice_direct_enable = bool(
            s.get_section_value("voice_direct", "enable", False)
        )
        self.voice_private_chat_enable = bool(
            s.get_section_value("voice_direct", "private_chat_enable", True)
        )
        self.voice_group_chat_enable = bool(
            s.get_section_value("voice_direct", "group_chat_enable", True)
        )
        self.voice_parse_reply = bool(
            s.get_section_value("voice_direct", "parse_reply_voice", True)
        )
        raw_fmt = str(
            s.get_section_value("voice_direct", "output_format", "mp3") or "mp3"
        ).strip().lower()
        self.voice_output_format = raw_fmt if raw_fmt in ("mp3", "wav") else "mp3"
        self.voice_mp3_bitrate_kbps = max(
            24,
            min(
                320,
                int(s.get_section_value("voice_direct", "mp3_bitrate_kbps", 64) or 64),
            ),
        )
        self.voice_max_size_mb = max(
            1.0,
            float(s.get_section_value("voice_direct", "max_size_mb", 15.0) or 15.0),
        )
        self.voice_auto_install_deps = bool(
            s.get_section_value("voice_direct", "auto_install_deps", True)
        )
        self.voice_prompt_hint = str(
            s.get_section_value(
                "voice_direct",
                "prompt_hint",
                "[用户发送了一条语音消息，请直接聆听附带的音频内容并自然回应]",
            )
            or ""
        ).strip()
        self.voice_sanitize_history = bool(
            s.get_section_value("voice_direct", "sanitize_history", True)
        )
        self.voice_history_placeholder = str(
            s.get_section_value(
                "voice_direct",
                "history_placeholder",
                "[用户发送了一条语音消息（已听取，音频原始数据已脱敏清理）]",
            )
            or "[用户发送了一条语音消息（已听取，音频原始数据已脱敏清理）]"
        ).strip()

        video_cfg = self.config.get("video_analysis")
        if isinstance(video_cfg, dict):
            self.video_analyzer.video_config = video_cfg
        self.coordinator.max_hold_seconds = self.session_hold_max_seconds

    def _on_settings_changed(self) -> None:
        self._apply_runtime_fields()
        self.bridge.invalidate_parsers()
        keepalive_key = (
            bool(
                self._web_settings.get_section_value(
                    "network", "cookie_keepalive_enable", True
                )
            ),
            float(
                self._web_settings.get_section_value(
                    "network", "cookie_keepalive_hours", 6.0
                )
                or 6.0
            ),
        )
        if getattr(self, "_last_keepalive_cfg", None) != keepalive_key:
            self._last_keepalive_cfg = keepalive_key
            self.cookie_keepalive.restart()
        if self.voice_direct_enable and self.voice_auto_install_deps:
            try:
                asyncio.create_task(
                    self._warm_check_voice_deps(),
                    name="link_parser_voice_deps_check",
                )
            except RuntimeError:
                pass

    async def _web_cookie_keepalive_api(self):
        """手动触发单平台或全部平台的 Cookie 访问保活并回写刷新字段。"""
        try:
            payload = await web.request.json()
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            return web.error_response("请求内容格式无效", status_code=400)

        platform_key = payload.get("platform")
        if platform_key is not None and not isinstance(platform_key, str):
            return web.error_response("platform 必须是字符串", status_code=400)

        try:
            results = await self.cookie_keepalive.run_once(
                platform_key=platform_key.strip() if isinstance(platform_key, str) and platform_key.strip() else None
            )
            snapshot = await self._web_settings.read_snapshot()
            return web.json_response(
                {"status": "ok", "data": {"results": results, "settings": snapshot}},
                headers={"Cache-Control": "no-store"},
            )
        except Exception as exc:
            logger.warning(f"[链接前置解析] 手动触发 Cookie 保活失败: {type(exc).__name__}: {exc}")
            return web.error_response("执行 Cookie 保活失败，请稍后重试。", status_code=500)

    async def _web_settings_api(self):
        headers = {"Cache-Control": "no-store"}
        if web.request.method == "GET":
            data = await self._web_settings.read_snapshot()
            return web.json_response({"status": "ok", "data": data}, headers=headers)
        try:
            payload = await web.request.json()
            data = await self._web_settings.update(payload)
            return web.json_response({"status": "ok", "data": data}, headers=headers)
        except SettingsValidationError as exc:
            return web.error_response(
                str(exc), status_code=409 if "重新加载" in str(exc) else 400
            )
        except Exception as exc:
            logger.warning(f"[链接前置解析] WebUI 设置保存失败: {type(exc).__name__}: {exc}")
            return web.error_response("设置保存失败，请重试。", status_code=500)

    async def _web_platform_login_api(self):
        """处理平台配置页中的扫码登录（结果写入本插件独立 Cookies）。"""
        auth_service = self.bridge.get_auth_service()
        if auth_service is None:
            return web.error_response("当前环境未加载多平台登录模块。", status_code=503)

        try:
            payload = await web.request.json()
        except Exception:
            return web.error_response("请求内容格式无效", status_code=400)
        if not isinstance(payload, dict):
            return web.error_response("请求内容格式无效", status_code=400)

        platform = payload.get("platform")
        action = payload.get("action")
        if not isinstance(platform, str) or not isinstance(action, str):
            return web.error_response("缺少有效的平台或操作", status_code=400)

        try:
            if action == "start":
                data = await auth_service.start_web_login(platform)
            elif action == "status":
                include_qr = payload.get("include_qr", False)
                if not isinstance(include_qr, bool):
                    return web.error_response("include_qr 必须是布尔值", status_code=400)
                data = auth_service.web_login_status(platform, include_qr=include_qr)
                if isinstance(data, dict) and data.get("status") == "success":
                    self.bridge.invalidate_parsers()
            elif action == "cancel":
                data = await auth_service.cancel_web_login(platform)
            else:
                return web.error_response("不支持的登录操作", status_code=400)
        except ValueError as exc:
            return web.error_response(str(exc), status_code=409)
        except Exception as exc:
            logger.warning(f"[链接前置解析] WebUI 平台扫码登录失败: {type(exc).__name__}: {exc}")
            return web.error_response("无法启动平台扫码登录，请稍后重试。", status_code=502)

        return web.json_response(
            {"status": "ok", "data": data}, headers={"Cache-Control": "no-store"}
        )

    @staticmethod
    def _is_notice_event(event: AstrMessageEvent) -> bool:
        try:
            raw = getattr(event.message_obj, "raw_message", None)
            if isinstance(raw, dict) and raw.get("post_type") == "notice":
                return True
        except Exception:
            pass
        return False

    @staticmethod
    def _is_group_triggered(event: AstrMessageEvent) -> bool:
        if getattr(event, "is_at_or_wake_command", False) or getattr(
            event, "is_wake", False
        ):
            return True
        self_id = str(event.get_self_id() or "")
        if not self_id:
            return False
        for seg in event.get_messages() or []:
            if isinstance(seg, At) and str(getattr(seg, "qq", "")) == self_id:
                return True
            if isinstance(seg, Reply) and str(getattr(seg, "sender_id", "")) == self_id:
                return True
        return False

    def _inject_result_into_event(
        self,
        event: AstrMessageEvent,
        context_block: str,
        image_refs: list[str],
    ) -> None:
        base_str = (event.message_str or "").strip()
        new_str = f"{base_str}\n\n{context_block}" if base_str else context_block
        event.message_str = new_str
        msg_obj = getattr(event, "message_obj", None)
        if msg_obj is not None:
            try:
                msg_obj.message_str = new_str
            except Exception:
                pass

        if msg_obj is not None and isinstance(getattr(msg_obj, "message", None), list):
            new_chain = []
            for seg in msg_obj.message:
                if seg.__class__.__name__ == "Json":
                    continue
                new_chain.append(seg)
            new_chain.append(Plain(text="\n\n" + context_block))
            for ref in image_refs:
                try:
                    new_chain.append(Image(file=ref))
                except TypeError:
                    try:
                        new_chain.append(
                            Image.fromBase64(ref.removeprefix("base64://"))
                        )
                    except Exception:
                        pass
                except Exception:
                    pass
            msg_obj.message = new_chain

        raw = getattr(msg_obj, "raw_message", None) if msg_obj is not None else None
        if isinstance(raw, dict):
            raw_chain = raw.get("message")
            if not isinstance(raw_chain, list):
                raw_chain = []
                raw["message"] = raw_chain
            cleaned_raw = [
                seg
                for seg in raw_chain
                if not (isinstance(seg, dict) and seg.get("type") == "json")
            ]
            cleaned_raw.append({"type": "text", "data": {"text": "\n\n" + context_block}})
            for ref in image_refs:
                cleaned_raw.append({"type": "image", "data": {"file": ref}})
            raw["message"] = cleaned_raw

        try:
            event.set_extra("link_context_parsed", True)
        except Exception:
            pass

    @staticmethod
    def _is_typing_notice(event: AstrMessageEvent) -> bool:
        try:
            raw = getattr(event.message_obj, "raw_message", None)
            return (
                isinstance(raw, dict)
                and raw.get("post_type") == "notice"
                and raw.get("sub_type") == "input_status"
            )
        except Exception:
            return False

    def _should_handle_voice_event(self, event: AstrMessageEvent) -> bool:
        if not self.voice_direct_enable:
            return False
        if self._is_notice_event(event):
            return False
        try:
            is_private = event.is_private_chat()
        except Exception:
            is_private = False
        if is_private:
            return self.voice_private_chat_enable
        return self.voice_group_chat_enable and self._is_group_triggered(event)

    @staticmethod
    def _strip_record_segments_from_event(
        event: AstrMessageEvent,
        *,
        strip_reply_records: bool,
        fallback_hint: str,
    ) -> None:
        """移除事件中的原始 Record 段（避免触发下游外部 STT），必要时补一句纯语音提示词以保证防抖与唤醒放行。"""
        msg_obj = getattr(event, "message_obj", None)
        if msg_obj is not None and isinstance(getattr(msg_obj, "message", None), list):
            cleaned_chain = []
            for seg in msg_obj.message:
                if isinstance(seg, Record):
                    continue
                if strip_reply_records and isinstance(seg, Reply) and getattr(seg, "chain", None):
                    try:
                        seg.chain = [c for c in (seg.chain or []) if not isinstance(c, Record)]
                    except Exception:
                        pass
                cleaned_chain.append(seg)
            has_text = bool((event.message_str or "").strip()) or any(
                isinstance(seg, Plain) and (seg.text or "").strip()
                for seg in cleaned_chain
            )
            if not has_text and fallback_hint:
                cleaned_chain.append(Plain(text=fallback_hint))
                event.message_str = fallback_hint
                try:
                    msg_obj.message_str = fallback_hint
                except Exception:
                    pass
            msg_obj.message = cleaned_chain

        raw = getattr(msg_obj, "raw_message", None) if msg_obj is not None else None
        if isinstance(raw, dict) and isinstance(raw.get("message"), list):
            cleaned_raw = [
                seg
                for seg in raw["message"]
                if not (isinstance(seg, dict) and seg.get("type") == "record")
            ]
            if fallback_hint and not any(
                isinstance(seg, dict)
                and seg.get("type") == "text"
                and str((seg.get("data") or {}).get("text", "")).strip()
                for seg in cleaned_raw
            ):
                cleaned_raw.append({"type": "text", "data": {"text": fallback_hint}})
            raw["message"] = cleaned_raw

    @filter.event_message_type(filter.EventMessageType.ALL, priority=1500)
    async def pre_convert_qq_voice(self, event: AstrMessageEvent):
        """高优先级拦截 QQ 语音：在外部 STT / qq_enhance(1000) / 防抖动(50) 之前转码为 MP3/WAV 并暂存直传 LLM。"""
        if not self._should_handle_voice_event(event):
            return

        records = self.voice_converter.extract_record_components(
            event, include_reply=self.voice_parse_reply
        )
        if not records and self.voice_parse_reply:
            records = await self.voice_converter.extract_reply_records_via_onebot(event)
        if not records:
            return

        uid = event.unified_msg_origin
        converted_items = []
        for record_comp, from_reply, raw_data in records:
            try:
                converted = await self.voice_converter.convert_record(
                    event,
                    record_comp,
                    raw_data=raw_data,
                    from_reply=from_reply,
                    output_format=self.voice_output_format,
                    bitrate_kbps=self.voice_mp3_bitrate_kbps,
                    max_size_mb=self.voice_max_size_mb,
                    auto_install_deps=self.voice_auto_install_deps,
                )
                converted_items.append(converted)
            except Exception as exc:
                logger.warning(
                    f"[链接前置解析·语音直传] QQ 语音转码失败（已保留原组件回退）: {type(exc).__name__}: {exc}"
                )

        if not converted_items:
            return

        self.voice_converter.enqueue_for_session(uid, converted_items)
        try:
            event.set_extra("link_parser_voice_direct_items", converted_items)
        except Exception:
            pass

        hint_text = (
            self.voice_prompt_hint
            or "[用户发送了一条语音消息，请直接聆听附带的音频内容并自然回应]"
        )
        self._strip_record_segments_from_event(
            event,
            strip_reply_records=self.voice_parse_reply,
            fallback_hint=hint_text,
        )
        summary = ", ".join(
            f"{item.output_format}({item.size_bytes / 1024:.1f}KB)"
            for item in converted_items
        )
        logger.info(
            f"[链接前置解析·语音直传] 已转换 {len(converted_items)} 条 QQ 语音 [{summary}]，"
            f"将跳过 STT 直接交给 LLM - 会话: {uid}"
        )

    @filter.on_llm_request(priority=10)
    async def inject_direct_voice_to_llm(
        self, event: AstrMessageEvent, req: ProviderRequest
    ):
        """在发往大模型前，把转换好的 MP3/WAV 语音注入请求，并对历史上下文里的旧音频块做温和文本化清理。"""
        if self.voice_sanitize_history:
            self._sanitize_audio_in_request_contexts(req)

        if not self.voice_direct_enable:
            return

        uid = event.unified_msg_origin
        items = self.voice_converter.pop_for_session(uid)
        if not items:
            extra_items = event.get_extra("link_parser_voice_direct_items")
            if isinstance(extra_items, list) and extra_items:
                items = list(extra_items)
                try:
                    event.set_extra("link_parser_voice_direct_items", None)
                except Exception:
                    pass
        if not items:
            return

        if req.audio_urls is None:
            req.audio_urls = []
        existing = set(req.audio_urls)
        added = 0
        for item in items:
            # 优先传持久化的本地绝对路径（如 .mp3/.wav），同时兼容直接传 data URL；
            # AstrBot 核心在 assemble_context / Provider 阶段会自动适配为 input_audio / Gemini inline audio。
            ref = item.audio_path if item.audio_path else item.to_data_url()
            if ref not in existing:
                req.audio_urls.append(ref)
                existing.add(ref)
                added += 1

        if added:
            try:
                event.set_extra("link_parser_voice_direct_injected", True)
            except Exception:
                pass
            if not (req.prompt or "").strip():
                req.prompt = (
                    self.voice_prompt_hint
                    or "[用户发送了一条语音消息，请直接聆听附带的音频内容并自然回应]"
                )
            logger.info(
                f"[链接前置解析·语音直传] 已向 LLM 请求注入 {added} 条转换后语音 "
                f"({', '.join(i.output_format for i in items)}) - 会话: {uid}"
            )

    def _voice_placeholder_text(self) -> str:
        return (
            self.voice_history_placeholder
            or "[用户发送了一条语音消息（已听取，音频原始数据已脱敏清理）]"
        )

    def _sanitize_audio_in_request_contexts(self, req: ProviderRequest) -> int:
        """防御性清理历史上下文里残留的 audio_url / input_audio 块，改为纯文本占位，防止后续插件或换模型报错。"""
        contexts = getattr(req, "contexts", None)
        if not isinstance(contexts, list) or not contexts:
            return 0
        placeholder = self._voice_placeholder_text()
        cleaned_count = 0
        for msg in contexts:
            if not isinstance(msg, dict):
                continue
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            has_audio = any(
                isinstance(part, dict)
                and part.get("type") in ("audio_url", "input_audio")
                for part in content
            )
            if not has_audio:
                continue
            new_parts = []
            added_placeholder = False
            for part in content:
                if isinstance(part, dict) and part.get("type") in ("audio_url", "input_audio"):
                    cleaned_count += 1
                    if not added_placeholder:
                        new_parts.append({"type": "text", "text": placeholder})
                        added_placeholder = True
                elif isinstance(part, dict) and part.get("type") == "text":
                    txt = str(part.get("text") or "").strip()
                    # 把过时的“[Audio Attachment: path ...]”或“请直接聆听附带的音频内容”顺手整理成干净记录
                    if txt.startswith("[Audio Attachment"):
                        continue
                    if self.voice_prompt_hint and txt == self.voice_prompt_hint:
                        if not added_placeholder:
                            new_parts.append({"type": "text", "text": placeholder})
                            added_placeholder = True
                        continue
                    new_parts.append(part)
                else:
                    new_parts.append(part)
            if not new_parts:
                new_parts = [{"type": "text", "text": placeholder}]
            if len(new_parts) == 1 and isinstance(new_parts[0], dict) and new_parts[0].get("type") == "text":
                msg["content"] = new_parts[0].get("text") or placeholder
            else:
                msg["content"] = new_parts
        return cleaned_count

    @staticmethod
    def _make_text_part(text: str) -> Any:
        if TextPart is not None:
            return TextPart(text=text)
        return {"type": "text", "text": text}

    @staticmethod
    def _is_audio_part_obj(part: Any) -> bool:
        if AudioURLPart is not None and isinstance(part, AudioURLPart):
            return True
        if isinstance(part, dict) and part.get("type") in ("audio_url", "input_audio"):
            return True
        return getattr(part, "type", None) in ("audio_url", "input_audio")

    @staticmethod
    def _extract_text_part_str(part: Any) -> str | None:
        if TextPart is not None and isinstance(part, TextPart):
            return str(getattr(part, "text", "") or "").strip()
        if isinstance(part, dict) and part.get("type") == "text":
            return str(part.get("text") or "").strip()
        if getattr(part, "type", None) == "text" and hasattr(part, "text"):
            return str(getattr(part, "text", "") or "").strip()
        return None

    def _sanitize_agent_run_messages(self, run_context: Any) -> int:
        messages = getattr(run_context, "messages", None)
        if not isinstance(messages, list) or not messages:
            return 0

        placeholder = self._voice_placeholder_text()
        replaced_messages = 0
        for msg in messages:
            if getattr(msg, "role", None) != "user":
                continue
            content = getattr(msg, "content", None)
            if not isinstance(content, list):
                continue
            if not any(self._is_audio_part_obj(part) for part in content):
                continue

            new_parts = []
            added_placeholder = False
            for part in content:
                if self._is_audio_part_obj(part):
                    if not added_placeholder:
                        new_parts.append(self._make_text_part(placeholder))
                        added_placeholder = True
                    continue
                txt = self._extract_text_part_str(part)
                if txt is not None:
                    if txt.startswith("[Audio Attachment"):
                        continue
                    if (self.voice_prompt_hint and txt == self.voice_prompt_hint) or txt == "[音频]":
                        if not added_placeholder:
                            new_parts.append(self._make_text_part(placeholder))
                            added_placeholder = True
                        continue
                new_parts.append(part)

            if not new_parts:
                new_parts = [self._make_text_part(placeholder)]

            # 若整条用户消息仅剩单一纯文本，压缩回纯字符串，兼容性最高
            if len(new_parts) == 1 and not getattr(new_parts[0], "_no_save", False):
                single_txt = self._extract_text_part_str(new_parts[0])
                msg.content = single_txt if single_txt is not None else new_parts
            else:
                msg.content = new_parts
            replaced_messages += 1

        return replaced_messages

    if hasattr(filter, "on_agent_done"):

        @filter.on_agent_done(priority=10)
        async def sanitize_direct_voice_before_history_save(
            self,
            event: AstrMessageEvent,
            run_context: Any,
            response: LLMResponse | None,
        ):
            """在 Agent 完成本轮响应、AstrBot 持久化会话历史之前，将用户消息中的二进制/路径音频块替换为纯文本占位。

            这样本轮大模型已经完整听取了音频，但落盘到上下文数据库的记录不再包含 audio_url / input_audio / 本地路径，
            彻底避免其他读取上下文的插件（记忆插件、日程生成、或切到不支持音频的模型）解析出错或体积膨胀。
            """
            if not self.voice_sanitize_history:
                return
            replaced_messages = self._sanitize_agent_run_messages(run_context)
            if replaced_messages:
                logger.info(
                    f"[链接前置解析·语音直传] 本轮回复已完成，已将 {replaced_messages} 条消息中的音频数据替换为文本占位再写入上下文历史"
                )

    @filter.event_message_type(filter.EventMessageType.ALL, priority=80)
    async def pre_parse_links(self, event: AstrMessageEvent):
        if not self.enable:
            return

        uid = event.unified_msg_origin

        if self._is_notice_event(event):
            if self._is_typing_notice(event) and self.coordinator.is_parsing(uid):
                try:
                    event.stop_event()
                except Exception:
                    pass
            return

        is_private = False
        try:
            is_private = event.is_private_chat()
        except Exception:
            is_private = False

        if is_private:
            if not self.private_chat_enable:
                return
        else:
            if not self.group_chat_enable:
                return
            if not self._is_group_triggered(event):
                return

        if is_private:
            while self.coordinator.is_parsing(uid):
                await self.coordinator.wait_if_parsing(uid)

        match_info = await self.bridge.find_matching_target(
            event, allow_reply_quote=self.parse_reply_quote
        )
        if match_info is None:
            return

        if is_private:
            while self.coordinator.is_parsing(uid):
                await self.coordinator.wait_if_parsing(uid)

        kind, target, _, _ = match_info
        if kind == "lofter":
            target_label = target
        elif kind == "ao3":
            target_label = f"ao3:{target[0]}"
        elif kind == "music":
            target_label = f"{target[0]}:{target[1]}"
        elif kind == "generic_web":
            target_label = f"web:{target}"
        else:
            target_label = getattr(target, "name", kind)
        logger.info(
            f"[链接前置解析] 命中可解析链接 ({target_label})，开始前置解析 - 会话: {uid}"
        )

        if is_private:
            self.coordinator.begin_parse(uid)

        try:
            output = await asyncio.wait_for(
                self.bridge.execute_parse(
                    match_info,
                    max_images=self.max_images,
                    inject_images=self.inject_images,
                    include_video_cover_when_analyzed=self.include_video_cover_when_analyzed,
                ),
                timeout=self.parse_timeout_seconds,
            )
            context_block = self.bridge.format_context_block(
                output,
                prefix=self.inject_prefix,
                max_text_length=self.max_text_length,
            )
            self._inject_result_into_event(event, context_block, output.image_refs)
            logger.info(
                f"[链接前置解析] 解析完成并已注入上下文 | 平台: {output.display_name} "
                f"| 图片: {len(output.image_refs)}张 | 视频理解: {'成功' if output.video_description else ('失败' if output.video_error else '无')} "
                f"- 会话: {uid}"
            )
        except TimeoutError:
            logger.warning(
                f"[链接前置解析] 链接解析超时（{self.parse_timeout_seconds}s），放行原消息 - 会话: {uid}"
            )
            fallback_block = (
                f"{self.inject_prefix}\n状态: 链接解析超时（超过 {int(self.parse_timeout_seconds)} 秒），已保留原消息。"
            )
            self._inject_result_into_event(event, fallback_block, [])
        except Exception as exc:
            logger.error(
                f"[链接前置解析] 执行前置解析时出现未预期异常: {type(exc).__name__}: {exc}"
            )
        finally:
            if is_private:
                self.coordinator.end_parse(uid)
