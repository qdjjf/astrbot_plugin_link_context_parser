from __future__ import annotations

import asyncio
from typing import Any

from astrbot.api import AstrBotConfig, logger, web
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import At, Image, Plain, Reply
from astrbot.api.star import Context, Star

from .cookie_manager import CookieKeepaliveManager
from .parser_bridge import MultiPlatformBridge
from .session_coordinator import DebounceSessionCoordinator
from .settings_service import (
    LinkContextSettingsService,
    ParserRuntimeConfigView,
    SettingsValidationError,
)
from .video_analyzer import VideoAnalyzer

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
            f"| 视频理解: {self._web_settings.get_section_value('video_analysis', 'enable', True)}"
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
