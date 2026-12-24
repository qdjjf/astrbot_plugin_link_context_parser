from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Iterator, Mapping, MutableMapping
from copy import deepcopy
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from astrbot.api import logger

FEATURES_KV_KEY = "link_context_parser_webui_settings_v1"
MAX_COOKIE_LENGTH = 16384
MAX_TOKEN_LENGTH = 512
MAX_GITHUB_TOKENS = 50
MAX_GITHUB_ACCOUNT_LENGTH = 128


class SettingsValidationError(ValueError):
    """WebUI 设置校验失败异常。"""


@dataclass(frozen=True)
class ParseTypeMeta:
    key: str
    name: str


@dataclass(frozen=True)
class PlatformMeta:
    key: str
    name: str
    cookie_key: str | None = None
    supports_qr_login: bool = False
    default_enabled: bool = True
    parse_types: tuple[ParseTypeMeta, ...] = ()
    has_token: bool = False


PLATFORM_CATALOG: tuple[PlatformMeta, ...] = (
    PlatformMeta(
        key="bilibili",
        name="B站",
        cookie_key="bilibili_cookies",
        supports_qr_login=True,
        default_enabled=True,
        parse_types=(
            ParseTypeMeta("video", "视频"),
            ParseTypeMeta("dynamic", "动态/图文"),
            ParseTypeMeta("article", "专栏文章"),
            ParseTypeMeta("live", "直播间"),
            ParseTypeMeta("bangumi", "番剧/影视介绍"),
            ParseTypeMeta("mall", "会员购/票务/商品"),
        ),
    ),
    PlatformMeta(
        key="douyin",
        name="抖音",
        cookie_key="douyin_cookies",
        supports_qr_login=True,
        default_enabled=True,
        parse_types=(
            ParseTypeMeta("video", "视频"),
            ParseTypeMeta("image_text", "图文"),
            ParseTypeMeta("live", "直播"),
            ParseTypeMeta("product", "商品"),
            ParseTypeMeta("music", "汽水音乐"),
        ),
    ),
    PlatformMeta(
        key="fanqie",
        name="番茄小说",
        cookie_key=None,
        supports_qr_login=False,
        default_enabled=True,
        parse_types=(ParseTypeMeta("novel", "小说分享"),),
    ),
    PlatformMeta(
        key="redbook",
        name="小红书",
        cookie_key="redbook_cookies",
        supports_qr_login=True,
        default_enabled=True,
        parse_types=(
            ParseTypeMeta("video_note", "视频笔记"),
            ParseTypeMeta("image_note", "图文笔记"),
        ),
    ),
    PlatformMeta(
        key="tieba",
        name="贴吧",
        cookie_key="tieba_cookies",
        supports_qr_login=True,
        default_enabled=True,
        parse_types=(ParseTypeMeta("post", "帖子"),),
    ),
    PlatformMeta(
        key="weibo",
        name="微博",
        cookie_key="weibo_cookies",
        supports_qr_login=True,
        default_enabled=True,
        parse_types=(
            ParseTypeMeta("post", "微博/转发"),
            ParseTypeMeta("article", "长文章"),
            ParseTypeMeta("video", "独立视频"),
        ),
    ),
    PlatformMeta(
        key="wechat",
        name="微信",
        cookie_key="wechat_yuanbao_cookies",
        supports_qr_login=True,
        default_enabled=True,
        parse_types=(
            ParseTypeMeta("article", "公众号文章"),
            ParseTypeMeta("channels", "视频号"),
        ),
    ),
    PlatformMeta(
        key="xiaoheihe",
        name="小黑盒",
        cookie_key="xiaoheihe_cookies",
        supports_qr_login=True,
        default_enabled=True,
        parse_types=(
            ParseTypeMeta("post", "社区帖子"),
            ParseTypeMeta("game", "游戏信息"),
        ),
    ),
    PlatformMeta(
        key="zhihu",
        name="知乎",
        cookie_key="zhihu_cookies",
        supports_qr_login=True,
        default_enabled=True,
        parse_types=(
            ParseTypeMeta("question_answer", "问题/回答"),
            ParseTypeMeta("article", "文章"),
            ParseTypeMeta("idea", "想法"),
        ),
    ),
    PlatformMeta(
        key="github",
        name="GitHub",
        cookie_key=None,
        supports_qr_login=False,
        default_enabled=True,
        parse_types=(ParseTypeMeta("repository", "仓库主页"),),
        has_token=True,
    ),
    PlatformMeta(
        key="qqchannel",
        name="腾讯频道",
        cookie_key=None,
        supports_qr_login=False,
        default_enabled=True,
        parse_types=(ParseTypeMeta("post", "频道帖子"),),
    ),
    PlatformMeta(
        key="qzone",
        name="QQ空间",
        cookie_key=None,
        supports_qr_login=False,
        default_enabled=True,
        parse_types=(ParseTypeMeta("post", "公开说说"),),
    ),
    PlatformMeta(
        key="pixiv",
        name="Pixiv",
        cookie_key=None,
        supports_qr_login=False,
        default_enabled=False,
        parse_types=(ParseTypeMeta("illustration", "插画作品"),),
    ),
    PlatformMeta(
        key="lofter",
        name="LOFTER",
        cookie_key="lofter_cookie",
        supports_qr_login=False,
        default_enabled=True,
        parse_types=(
            ParseTypeMeta("text_post", "文字/图文帖子"),
            ParseTypeMeta("video_post", "视频帖子"),
        ),
    ),
    PlatformMeta(
        key="ao3",
        name="AO3",
        cookie_key="ao3_cookies",
        supports_qr_login=False,
        default_enabled=True,
        parse_types=(
            ParseTypeMeta("work", "作品/章节"),
            ParseTypeMeta("series", "系列合集"),
        ),
    ),
    PlatformMeta(
        key="netease_music",
        name="网易云音乐",
        cookie_key="netease_music_cookies",
        supports_qr_login=False,
        default_enabled=True,
        parse_types=(
            ParseTypeMeta("song", "单曲/歌词"),
            ParseTypeMeta("playlist", "歌单"),
            ParseTypeMeta("album", "专辑"),
            ParseTypeMeta("dj_program", "播客/电台"),
        ),
    ),
    PlatformMeta(
        key="qq_music",
        name="QQ音乐",
        cookie_key="qq_music_cookies",
        supports_qr_login=False,
        default_enabled=True,
        parse_types=(
            ParseTypeMeta("song", "单曲/歌词"),
            ParseTypeMeta("playlist", "歌单"),
            ParseTypeMeta("album", "专辑"),
        ),
    ),
    PlatformMeta(
        key="apple_music",
        name="Apple Music",
        cookie_key=None,
        supports_qr_login=False,
        default_enabled=True,
        parse_types=(
            ParseTypeMeta("song", "单曲"),
            ParseTypeMeta("album", "专辑"),
        ),
    ),
    PlatformMeta(
        key="spotify",
        name="Spotify",
        cookie_key=None,
        supports_qr_login=False,
        default_enabled=True,
        parse_types=(
            ParseTypeMeta("song", "单曲"),
            ParseTypeMeta("album", "专辑"),
            ParseTypeMeta("playlist", "歌单"),
        ),
    ),
    PlatformMeta(
        key="kuwo_music",
        name="酷我音乐",
        cookie_key=None,
        supports_qr_login=False,
        default_enabled=True,
        parse_types=(ParseTypeMeta("song", "单曲/歌词"),),
    ),
    PlatformMeta(
        key="kugou_music",
        name="酷狗音乐",
        cookie_key=None,
        supports_qr_login=False,
        default_enabled=True,
        parse_types=(ParseTypeMeta("song", "单曲"),),
    ),
    PlatformMeta(
        key="jd",
        name="京东",
        cookie_key="jd_cookies",
        supports_qr_login=False,
        default_enabled=True,
        parse_types=(ParseTypeMeta("product", "商品详情"),),
    ),
    PlatformMeta(
        key="taobao",
        name="淘宝/天猫",
        cookie_key="taobao_cookies",
        supports_qr_login=False,
        default_enabled=True,
        parse_types=(ParseTypeMeta("product", "商品详情"),),
    ),
    PlatformMeta(
        key="pinduoduo",
        name="拼多多",
        cookie_key="pinduoduo_cookies",
        supports_qr_login=False,
        default_enabled=True,
        parse_types=(ParseTypeMeta("product", "商品详情"),),
    ),
    PlatformMeta(
        key="generic_web",
        name="通用网页兜底",
        cookie_key=None,
        supports_qr_login=False,
        default_enabled=True,
        parse_types=(ParseTypeMeta("webpage", "通用网页正文"),),
    ),
)

PLATFORM_BY_KEY: dict[str, PlatformMeta] = {item.key: item for item in PLATFORM_CATALOG}

# 配置字段定义，驱动 WebUI 渲染与后端校验
BASIC_FIELDS: tuple[dict[str, Any], ...] = (
    {
        "key": "enable",
        "section": "basic",
        "label": "启用链接前置解析",
        "hint": "关闭后插件不再拦截或解析链接。",
        "type": "bool",
        "default": True,
    },
    {
        "key": "private_chat_enable",
        "section": "basic",
        "label": "私聊启用自动解析",
        "hint": "私聊收到链接或 QQ 卡片时自动前置解析，并与消息防抖动插件协同等待。",
        "type": "bool",
        "default": True,
    },
    {
        "key": "group_chat_enable",
        "section": "basic",
        "label": "群聊仅触发回复时解析",
        "hint": "群聊仅在机器人被 @、被引用回复或命中唤醒词时执行解析。",
        "type": "bool",
        "default": True,
    },
    {
        "key": "parse_reply_quote",
        "section": "basic",
        "label": "解析被引用消息中的链接/卡片",
        "hint": "当本条消息没有链接但引用了一条包含链接/卡片的消息时，解析被引用的内容。",
        "type": "bool",
        "default": True,
    },
    {
        "key": "inject_images",
        "section": "basic",
        "label": "将解析出的图片注入消息上下文",
        "hint": "把帖子配图固化为图片组件注入事件，供多模态模型直接查看。",
        "type": "bool",
        "default": True,
    },
    {
        "key": "max_images",
        "section": "basic",
        "label": "单条链接最多注入图片数",
        "hint": "避免长图文一次塞入过多图片撑爆上下文。",
        "type": "int",
        "default": 6,
        "min": 0,
        "max": 20,
    },
    {
        "key": "include_video_cover_when_analyzed",
        "section": "basic",
        "label": "视频理解成功后仍附带封面图",
        "hint": "关闭时视频理解成功不再额外塞入封面图；失败时自动回退附带封面。",
        "type": "bool",
        "default": False,
    },
    {
        "key": "max_text_length",
        "section": "basic",
        "label": "注入正文最大字数",
        "hint": "单条链接解析正文超出该字数后自动截断。",
        "type": "int",
        "default": 3500,
        "min": 200,
        "max": 30000,
    },
    {
        "key": "parse_timeout_seconds",
        "section": "basic",
        "label": "单条链接解析超时（秒）",
        "hint": "包含图文抓取与视频理解在内的总超时上限。",
        "type": "float",
        "default": 90.0,
        "min": 10.0,
        "max": 600.0,
    },
    {
        "key": "session_hold_max_seconds",
        "section": "basic",
        "label": "同会话等待锁上限（秒）",
        "hint": "解析期间暂停消息防抖动并挂起同会话后续消息的最长时长。",
        "type": "float",
        "default": 180.0,
        "min": 30.0,
        "max": 600.0,
    },
    {
        "key": "inject_prefix",
        "section": "basic",
        "label": "解析结果注入标签",
        "hint": "注入消息上下文时的结构化标题前缀。",
        "type": "string",
        "default": "[链接内容解析]",
    },
)

VIDEO_FIELDS: tuple[dict[str, Any], ...] = (
    {
        "key": "enable",
        "section": "video_analysis",
        "label": "启用视频内容理解",
        "hint": "解析到视频时自动下载并交由 Gemini 接口看懂视频画面与声音。",
        "type": "bool",
        "default": True,
    },
    {
        "key": "api_url",
        "section": "video_analysis",
        "label": "Gemini API 地址",
        "hint": "例如 https://generativelanguage.googleapis.com 或自定义中转地址。",
        "type": "string",
        "default": "https://generativelanguage.googleapis.com",
    },
    {
        "key": "api_key",
        "section": "video_analysis",
        "label": "Gemini API Key",
        "hint": "用于调用 Gemini 视频理解接口的 API Key。",
        "type": "string",
        "default": "",
    },
    {
        "key": "model_id",
        "section": "video_analysis",
        "label": "视频分析模型 ID",
        "hint": "如 gemini-2.5-flash。",
        "type": "string",
        "default": "gemini-2.5-flash",
    },
    {
        "key": "upload_mode",
        "section": "video_analysis",
        "label": "视频上传方式",
        "hint": "File API 适合较大视频；部分中转站不支持 File API 时会自动回退 Inline Base64。",
        "type": "string",
        "default": "file_api",
        "options": ["file_api", "inline_base64"],
        "labels": ["File API（推荐）", "Inline Base64"],
    },
    {
        "key": "size_limit_mb",
        "section": "video_analysis",
        "label": "视频下载体积上限（MB）",
        "hint": "超过该大小的视频将跳过下载理解（默认 50MB）。",
        "type": "float",
        "default": 50.0,
        "min": 1.0,
        "max": 500.0,
    },
    {
        "key": "timeout",
        "section": "video_analysis",
        "label": "视频分析超时秒数",
        "hint": "单次视频下载与理解接口调用超时上限（默认 120 秒）。",
        "type": "int",
        "default": 120,
        "min": 10,
        "max": 600,
    },
    {
        "key": "prompt",
        "section": "video_analysis",
        "label": "视频分析提示词",
        "hint": "留空使用内置默认提示词；支持 Shift + Enter 换行，按 Enter 应用。",
        "type": "text",
        "default": "",
    },
)

NETWORK_FIELDS: tuple[dict[str, Any], ...] = (
    {
        "key": "request_timeout_seconds",
        "section": "network",
        "label": "单平台请求超时（秒）",
        "hint": "解析平台接口时的 HTTP 请求超时时间。",
        "type": "int",
        "default": 30,
        "min": 3,
        "max": 180,
    },
    {
        "key": "image_download_concurrency",
        "section": "network",
        "label": "图片下载并发数",
        "hint": "同时下载的图片数量，范围 1～16。",
        "type": "int",
        "default": 4,
        "min": 1,
        "max": 16,
    },
    {
        "key": "bilibili_video_quality",
        "section": "network",
        "label": "B站视频清晰度",
        "hint": "拉取 B站视频流用于视频理解时的目标清晰度。",
        "type": "string",
        "default": "16",
        "options": ["16", "32", "64", "80", "112"],
        "labels": ["360P", "480P", "720P", "1080P", "1080P 高码率"],
    },
    {
        "key": "proxy_url",
        "section": "network",
        "label": "代理地址",
        "hint": "选填，支持 HTTP/HTTPS 代理，供下方已开启平台代理的站点使用。",
        "type": "string",
        "default": "",
    },
    {
        "key": "cookie_keepalive_enable",
        "section": "network",
        "label": "启用 Cookie 定时访问保活",
        "hint": "定时携带当前 Cookies 访问对应平台并将服务端下发的新字段自动合并回写，延长登录态有效期。",
        "type": "bool",
        "default": True,
    },
    {
        "key": "cookie_keepalive_hours",
        "section": "network",
        "label": "Cookie 保活巡检间隔（小时）",
        "hint": "每隔多少小时自动访问一次已配置 Cookie 的平台，范围 0.5～168 小时，默认 6 小时。",
        "type": "float",
        "default": 6.0,
        "min": 0.5,
        "max": 168.0,
    },
    {
        "key": "cookie_keepalive_browser_enable",
        "section": "network",
        "label": "启用无头浏览器（Cookie 保活 / 反爬 / 动态网页回退）",
        "hint": "开启后优先使用本机已有的 Chrome/Chromium/Playwright 无头浏览器辅助保活、过 Cloudflare 及抓取动态网页。",
        "type": "bool",
        "default": True,
    },
    {
        "key": "auto_install_browser",
        "section": "network",
        "label": "未检测到无头浏览器时自动安装 Chromium",
        "hint": "开启后，若本机未找到可用 Chrome/Chromium/Playwright 浏览器，将自动安装 Playwright Chromium 到插件数据目录。",
        "type": "bool",
        "default": True,
    },
)

VOICE_FIELDS: tuple[dict[str, Any], ...] = (
    {
        "key": "enable",
        "section": "voice_direct",
        "label": "启用 QQ 语音直传 LLM",
        "hint": "不经语音转文字（STT），将收到的 QQ 语音转为 mp3/wav 直接提交给支持音频的多模态大模型（建议先关闭外部 STT 或 qq_enhance 语音回退，避免重复转写）。",
        "type": "bool",
        "default": False,
    },
    {
        "key": "private_chat_enable",
        "section": "voice_direct",
        "label": "私聊启用语音直传",
        "hint": "私聊收到语音时自动转码并与防抖动插件协同，随本轮消息一起交给大模型。",
        "type": "bool",
        "default": True,
    },
    {
        "key": "group_chat_enable",
        "section": "voice_direct",
        "label": "群聊启用语音直传（仅触发回复时）",
        "hint": "群聊仅在机器人被 @、被引用回复或命中唤醒词时处理语音直传。",
        "type": "bool",
        "default": True,
    },
    {
        "key": "parse_reply_voice",
        "section": "voice_direct",
        "label": "支持引用消息中的 QQ 语音",
        "hint": "当用户引用了一条语音消息回复时，也把被引用的语音转码后直传给大模型。",
        "type": "bool",
        "default": True,
    },
    {
        "key": "output_format",
        "section": "voice_direct",
        "label": "目标音频格式",
        "hint": "优先转为 mp3（体积小、通用性强）或 wav（无损 PCM）；若目标为 mp3 但本机缺少编码器会自动回退 wav。",
        "type": "string",
        "default": "mp3",
        "options": ["mp3", "wav"],
        "labels": ["MP3（体积小，推荐）", "WAV（无损 PCM）"],
    },
    {
        "key": "mp3_bitrate_kbps",
        "section": "voice_direct",
        "label": "MP3 码率（kbps）",
        "hint": "仅输出格式为 mp3 时生效，范围 24～320 kbps，人声推荐 64 kbps。",
        "type": "int",
        "default": 64,
        "min": 24,
        "max": 320,
    },
    {
        "key": "max_size_mb",
        "section": "voice_direct",
        "label": "单条语音体积上限（MB）",
        "hint": "超过该体积的语音将跳过直传（范围 1～50 MB，默认 15 MB）。",
        "type": "float",
        "default": 15.0,
        "min": 1.0,
        "max": 50.0,
    },
    {
        "key": "auto_install_deps",
        "section": "voice_direct",
        "label": "缺失音频依赖时自动安装",
        "hint": "检测到缺少 silk-python 或 ffmpeg（imageio-ffmpeg）时自动在后台安装。",
        "type": "bool",
        "default": True,
    },
    {
        "key": "prompt_hint",
        "section": "voice_direct",
        "label": "纯语音附带提示词",
        "hint": "用户只发语音未发文字时附带的简短提示，引导大模型直接听音频并回应。",
        "type": "string",
        "default": "[用户发送了一条语音消息，请直接聆听附带的音频内容并自然回应]",
    },
    {
        "key": "sanitize_history",
        "section": "voice_direct",
        "label": "回复后将历史里的音频替换为文本占位",
        "hint": "开启后，本轮回复完成写入上下文历史前会自动把原始音频数据替换为简短文本占位，避免数据库膨胀或其他插件读取上下文报错。",
        "type": "bool",
        "default": True,
    },
    {
        "key": "history_placeholder",
        "section": "voice_direct",
        "label": "历史记录音频占位文本",
        "hint": "本轮听取完语音后，落盘保存到上下文历史里的替代文本。",
        "type": "string",
        "default": "[用户发送了一条语音消息（已听取，音频原始数据已脱敏清理）]",
    },
)

ALL_FIELD_SPECS: dict[tuple[str, str], dict[str, Any]] = {
    (spec["section"], spec["key"]): spec
    for spec in (*BASIC_FIELDS, *VIDEO_FIELDS, *NETWORK_FIELDS, *VOICE_FIELDS)
}


def validate_proxy_url(proxy_url: str) -> None:
    if not proxy_url:
        return
    try:
        parsed = urlsplit(proxy_url)
        port = parsed.port
    except (TypeError, ValueError):
        raise SettingsValidationError("代理地址不是有效的 HTTP/HTTPS URL") from None
    if (
        any(ch.isspace() or ord(ch) < 32 for ch in proxy_url)
        or parsed.scheme.lower() not in {"http", "https"}
        or not parsed.hostname
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
        or port == 0
    ):
        raise SettingsValidationError("代理地址不是有效的 HTTP/HTTPS URL")


class ParserRuntimeConfigView(MutableMapping[str, Any]):
    """适配多平台解析器与扫码登录 Provider 的运行时配置视图。

    特点：
    1. 读取完全基于本插件自身的 AstrBotConfig（独立开关、独立 Cookies、独立代理、独立参数）。
    2. 写入 cookies（例如扫码登录成功时 CookieStore 写回）自动落入本插件的 config["cookies"]
       并触发本插件的 save_config()，彻底独立，不污染 astrbot_plugin_multi_parser。
    3. 动态映射 network 分组里的 request_timeout_seconds / proxy_url / bilibili_video_quality /
       github_token / image_download_concurrency 到顶层键，与 multi_parser 解析器期望的键名完全兼容。
    """

    NETWORK_PROMOTED_KEYS = frozenset(
        {
            "request_timeout_seconds",
            "image_download_concurrency",
            "bilibili_video_quality",
            "github_token",
            "proxy_url",
        }
    )

    def __init__(self, plugin_config: MutableMapping[str, Any]):
        self._config = plugin_config
        self._parse_types: dict[str, dict[str, bool]] = {
            item.key: {pt.key: True for pt in item.parse_types}
            for item in PLATFORM_CATALOG
        }

    def replace_parse_types(self, value: Mapping[str, Mapping[str, bool]]) -> None:
        self._parse_types = {
            str(platform): {str(k): bool(v) for k, v in features.items()}
            for platform, features in value.items()
        }

    def _section(self, name: str) -> MutableMapping[str, Any]:
        val = self._config.get(name)
        if isinstance(val, MutableMapping):
            return val
        new_sec: dict[str, Any] = {}
        self._config[name] = new_sec
        return new_sec

    def __getitem__(self, key: str) -> Any:
        if key == "platform_feature_switches":
            return self._parse_types
        if key in self.NETWORK_PROMOTED_KEYS:
            net = self._config.get("network")
            if isinstance(net, Mapping) and key in net:
                return net[key]
        if key in self._config:
            if key == "cookies":
                from .cookie_manager import normalize_cookie_input

                raw_cookies = self._config[key]
                if isinstance(raw_cookies, Mapping):
                    cleaned = dict(raw_cookies)
                    for ck, cv in list(cleaned.items()):
                        if isinstance(cv, str) and cv.strip() and cv.lstrip()[:1] in "[{":
                            try:
                                norm, _, _ = normalize_cookie_input(cv)
                                cleaned[ck] = norm
                            except ValueError:
                                pass
                    return cleaned
            return self._config[key]
        raise KeyError(key)

    def __setitem__(self, key: str, value: Any) -> None:
        if key in self.NETWORK_PROMOTED_KEYS:
            self._section("network")[key] = value
            return
        self._config[key] = value

    def __delitem__(self, key: str) -> None:
        if key in self.NETWORK_PROMOTED_KEYS:
            net = self._config.get("network")
            if isinstance(net, MutableMapping) and key in net:
                del net[key]
                return
        del self._config[key]

    def __iter__(self) -> Iterator[str]:
        seen: set[str] = set()
        for k in self._config:
            seen.add(k)
            yield k
        for k in self.NETWORK_PROMOTED_KEYS:
            if k not in seen:
                seen.add(k)
                yield k
        if "platform_feature_switches" not in seen:
            yield "platform_feature_switches"

    def __len__(self) -> int:
        return sum(1 for _ in self)

    def save_config(self) -> None:
        save_fn = getattr(self._config, "save_config", None)
        if callable(save_fn):
            save_fn()


class LinkContextSettingsService:
    """本插件独立设置中心：支持读取快照、即时更新持久化、KV 保存解析类型细项。"""

    def __init__(
        self,
        config: MutableMapping[str, Any],
        runtime_config: ParserRuntimeConfigView,
        *,
        read_store: Callable[[str, Any], Awaitable[Any]],
        write_store: Callable[[str, Any], Awaitable[None]],
        on_changed: Callable[[], None] | None = None,
    ):
        self.config = config
        self.runtime_config = runtime_config
        self.read_store = read_store
        self.write_store = write_store
        self.on_changed = on_changed
        self._lock = asyncio.Lock()
        self._revision = 0
        self._parse_types: dict[str, dict[str, bool]] = self._default_parse_types()
        self._keepalive_status_provider: Callable[[], dict[str, dict[str, Any]]] | None = None
        self._ensure_sections()

    def bind_keepalive_status_provider(
        self, provider: Callable[[], dict[str, dict[str, Any]]]
    ) -> None:
        self._keepalive_status_provider = provider

    @staticmethod
    def _default_parse_types() -> dict[str, dict[str, bool]]:
        return {
            item.key: {pt.key: True for pt in item.parse_types}
            for item in PLATFORM_CATALOG
        }

    def _ensure_sections(self) -> None:
        for sec in (
            "basic",
            "platform_switches",
            "cookies",
            "network",
            "proxy_switches",
            "video_analysis",
            "voice_direct",
        ):
            if not isinstance(self.config.get(sec), MutableMapping):
                self.config[sec] = {}

        # 兼容极早期版本的 platforms 字段，自动平滑迁移 lofter_cookie 到 cookies 分组
        legacy_platforms = self.config.get("platforms")
        if isinstance(legacy_platforms, Mapping):
            legacy_cookie = str(legacy_platforms.get("lofter_cookie", "") or "").strip()
            if legacy_cookie and not str(self.config["cookies"].get("lofter_cookie", "") or "").strip():
                self.config["cookies"]["lofter_cookie"] = legacy_cookie
            if "enable_lofter" in legacy_platforms and "lofter" not in self.config["platform_switches"]:
                self.config["platform_switches"]["lofter"] = bool(legacy_platforms["enable_lofter"])

    async def load(self) -> None:
        stored = await self.read_store(FEATURES_KV_KEY, {})
        if isinstance(stored, Mapping):
            raw_types = stored.get("parse_types")
            if isinstance(raw_types, Mapping):
                merged = self._default_parse_types()
                for pkey, feats in raw_types.items():
                    if pkey in merged and isinstance(feats, Mapping):
                        for fkey, enabled in feats.items():
                            if fkey in merged[pkey] and isinstance(enabled, bool):
                                merged[pkey][fkey] = enabled
                self._parse_types = merged
            rev = stored.get("revision", 0)
            if type(rev) is int and rev >= 0:
                self._revision = rev
        self.runtime_config.replace_parse_types(self._parse_types)

    def get_section_value(self, section: str, key: str, default: Any = None) -> Any:
        sec = self.config.get(section)
        if isinstance(sec, Mapping) and key in sec:
            return sec[key]
        return default

    def platform_enabled(self, key: str) -> bool:
        meta = PLATFORM_BY_KEY.get(key)
        default = meta.default_enabled if meta else True
        switches = self.config.get("platform_switches")
        if isinstance(switches, Mapping) and isinstance(switches.get(key), bool):
            return switches[key]
        return default

    def platform_proxy_enabled(self, key: str) -> bool:
        switches = self.config.get("proxy_switches")
        if isinstance(switches, Mapping) and isinstance(switches.get(key), bool):
            return switches[key]
        return False

    def parse_type_enabled(self, platform_key: str, type_key: str) -> bool:
        return bool(self._parse_types.get(platform_key, {}).get(type_key, True))

    def get_cookie(self, platform_key: str) -> str:
        meta = PLATFORM_BY_KEY.get(platform_key)
        if not meta or not meta.cookie_key:
            return ""
        cookies = self.config.get("cookies")
        if isinstance(cookies, Mapping):
            val = cookies.get(meta.cookie_key, "")
            if isinstance(val, str):
                return val.strip()
        return ""

    @staticmethod
    def _validate_github_token_str(token: Any) -> str:
        if (
            not isinstance(token, str)
            or len(token) > MAX_TOKEN_LENGTH
            or any(c in token for c in "\r\n\x00")
        ):
            raise SettingsValidationError("GitHub Token 格式无效或过长")
        return token.strip()

    @staticmethod
    def _validate_github_account_str(account: Any) -> str:
        if (
            not isinstance(account, str)
            or len(account) > MAX_GITHUB_ACCOUNT_LENGTH
            or any(c in account for c in "\r\n\x00")
        ):
            raise SettingsValidationError("GitHub 账号名格式无效或过长")
        return account.strip()

    def _parse_github_tokens_raw(self) -> list[dict[str, str]]:
        raw = self.get_section_value("network", "github_tokens", "[]")
        items: Any = []
        if isinstance(raw, str):
            text = raw.strip()
            if text:
                try:
                    items = json.loads(text)
                except ValueError:
                    items = []
        elif isinstance(raw, list):
            items = raw

        result: list[dict[str, str]] = []
        seen: set[str] = set()
        if isinstance(items, list):
            for entry in items:
                if not isinstance(entry, Mapping):
                    continue
                account = str(entry.get("account", "") or "").strip()
                token = str(entry.get("token", "") or "").strip()
                if not account or not token:
                    continue
                if len(account) > MAX_GITHUB_ACCOUNT_LENGTH or len(token) > MAX_TOKEN_LENGTH:
                    continue
                if any(c in account for c in "\r\n\x00") or any(c in token for c in "\r\n\x00"):
                    continue
                if account in seen:
                    continue
                seen.add(account)
                result.append({"account": account, "token": token})
                if len(result) >= MAX_GITHUB_TOKENS:
                    break
        return result

    def _get_github_token_state(self) -> tuple[list[dict[str, str]], str, str]:
        """返回 (items, active_account, current_token)，自动兼容历史单 Token 配置。"""
        items = self._parse_github_tokens_raw()
        current_token = str(self.get_section_value("network", "github_token", "") or "").strip()
        active_account = str(
            self.get_section_value("network", "github_active_account", "") or ""
        ).strip()

        if current_token and not any(it["token"] == current_token for it in items):
            fallback_name = active_account or "默认账号"
            if any(it["account"] == fallback_name for it in items):
                idx = 1
                while any(it["account"] == f"{fallback_name}_{idx}" for it in items):
                    idx += 1
                fallback_name = f"{fallback_name}_{idx}"
            items = [{"account": fallback_name, "token": current_token}, *items]

        if active_account:
            matched = next((it for it in items if it["account"] == active_account), None)
            if matched is not None:
                if not current_token:
                    current_token = matched["token"]
            else:
                active_account = ""

        if not active_account and current_token:
            matched_by_tok = next((it for it in items if it["token"] == current_token), None)
            if matched_by_tok is not None:
                active_account = matched_by_tok["account"]

        return items, active_account, current_token

    def _write_github_token_state(
        self, items: list[dict[str, str]], active_account: str
    ) -> None:
        self._ensure_sections()
        net = self.config["network"]
        net["github_tokens"] = json.dumps(items, ensure_ascii=False)
        matched = next((it for it in items if it["account"] == active_account), None)
        if matched is not None:
            net["github_active_account"] = matched["account"]
            net["github_token"] = matched["token"]
        else:
            net["github_active_account"] = ""
            net["github_token"] = ""

    async def normalize_existing_cookies(self) -> bool:
        """启动时检查已有配置里是否直接手填了 JSON Cookies，若有则自动标准化并持久化。"""
        from .cookie_manager import normalize_cookie_input

        changed = False
        async with self._lock:
            self._ensure_sections()
            for meta in PLATFORM_CATALOG:
                if not meta.cookie_key:
                    continue
                raw = str(self.config["cookies"].get(meta.cookie_key, "") or "").strip()
                if not raw:
                    continue
                if raw[0] in "[{":
                    try:
                        normalized, was_json, count = normalize_cookie_input(raw)
                    except ValueError as exc:
                        logger.warning(
                            f"[链接前置解析] {meta.name} 已存 JSON Cookie 无法自动解析: {exc}"
                        )
                        continue
                    if was_json and normalized and normalized != raw:
                        self.config["cookies"][meta.cookie_key] = normalized
                        changed = True
                        logger.info(
                            f"[链接前置解析] 已自动将 {meta.name} JSON Cookies 标准化为 {count} 个字段"
                        )
            if changed:
                await self._save_native_config()
                if self.on_changed:
                    try:
                        self.on_changed()
                    except Exception as exc:
                        logger.debug(f"[链接前置解析] Cookie 标准化后热更新异常: {exc}")
        return changed

    async def set_cookie_internal(self, platform_key: str, cookie_header: str) -> None:
        """供保活任务等内部流程安全更新单平台 Cookie（不干扰 WebUI 版本号冲突，仍持久化并刷新解析器）。"""
        meta = PLATFORM_BY_KEY.get(platform_key)
        if meta is None or not meta.cookie_key:
            return
        async with self._lock:
            self._ensure_sections()
            old_val = str(self.config["cookies"].get(meta.cookie_key, "") or "").strip()
            new_val = cookie_header.strip()
            if old_val == new_val:
                return
            self.config["cookies"][meta.cookie_key] = new_val
            await self._save_native_config()
            if self.on_changed:
                try:
                    self.on_changed()
                except Exception as exc:
                    logger.debug(f"[链接前置解析] 保活写回后热更新异常: {exc}")

    async def read_snapshot(self) -> dict[str, Any]:
        async with self._lock:
            return self.snapshot()

    def _serialize_fields(self, specs: tuple[dict[str, Any], ...]) -> list[dict[str, Any]]:
        out = []
        for spec in specs:
            val = self.get_section_value(spec["section"], spec["key"], spec["default"])
            if val is None:
                val = spec["default"]
            out.append(
                {
                    "section": spec["section"],
                    "key": spec["key"],
                    "label": spec["label"],
                    "hint": spec["hint"],
                    "type": spec["type"],
                    "value": val,
                    "options": spec.get("options", []),
                    "labels": spec.get("labels", []),
                    "min": spec.get("min"),
                    "max": spec.get("max"),
                }
            )
        return out

    def snapshot(self) -> dict[str, Any]:
        keepalive_map = (
            self._keepalive_status_provider()
            if self._keepalive_status_provider is not None
            else {}
        )
        platforms = []
        for meta in PLATFORM_CATALOG:
            item: dict[str, Any] = {
                "key": meta.key,
                "name": meta.name,
                "supports_qr_login": meta.supports_qr_login,
                "enabled": self.platform_enabled(meta.key),
                "proxy_enabled": self.platform_proxy_enabled(meta.key),
                "parse_types": [
                    {
                        "key": pt.key,
                        "name": pt.name,
                        "enabled": self.parse_type_enabled(meta.key, pt.key),
                    }
                    for pt in meta.parse_types
                ],
                "cookie": {
                    "supported": meta.cookie_key is not None,
                    "key": meta.cookie_key or "",
                    "value": self.get_cookie(meta.key),
                    "keepalive": keepalive_map.get(meta.key),
                },
            }
            if meta.has_token:
                gh_items, gh_active, gh_current = self._get_github_token_state()
                item["token"] = {
                    "value": gh_current,
                    "active_account": gh_active,
                    "items": gh_items,
                }
            platforms.append(item)

        return {
            "revision": self._revision,
            "scope": "链接前置解析 · 独立配置",
            "platforms": platforms,
            "groups": {
                "basic": [
                    {
                        "title": "触发范围与会话协同",
                        "fields": self._serialize_fields(BASIC_FIELDS[:4]),
                    },
                    {
                        "title": "注入内容与超时控制",
                        "fields": self._serialize_fields(BASIC_FIELDS[4:]),
                    },
                ],
                "video": [
                    {
                        "title": "Gemini 视频理解配置",
                        "fields": self._serialize_fields(VIDEO_FIELDS),
                    }
                ],
                "voice": [
                    {
                        "title": "QQ 语音直传大模型设置",
                        "fields": self._serialize_fields(VOICE_FIELDS),
                    }
                ],
                "network": [
                    {
                        "title": "请求、画质与代理设置",
                        "fields": self._serialize_fields(NETWORK_FIELDS),
                    }
                ],
            },
        }

    async def update(self, payload: Any) -> dict[str, Any]:
        operation = asyncio.create_task(self._update(payload))
        try:
            return await asyncio.shield(operation)
        except asyncio.CancelledError:
            await asyncio.gather(operation, return_exceptions=True)
            raise

    async def _update(self, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise SettingsValidationError("请求内容格式无效")

        allowed = {
            "revision",
            "platform_switches",
            "parse_types",
            "cookies",
            "clear_cookies",
            "github_token",
            "github_tokens",
            "proxy_switches",
            "section_settings",
        }
        if set(payload) - allowed:
            raise SettingsValidationError("请求包含不支持的配置字段")

        expected_revision = payload.get("revision")
        if type(expected_revision) is not int:
            raise SettingsValidationError("缺少有效的配置版本号")

        async with self._lock:
            if expected_revision != self._revision:
                raise SettingsValidationError("配置已被其他页面更新，请重新加载")

            self._ensure_sections()
            backup_config = {
                sec: deepcopy(dict(self.config.get(sec, {})))
                for sec in (
                    "basic",
                    "platform_switches",
                    "cookies",
                    "network",
                    "proxy_switches",
                    "video_analysis",
                    "voice_direct",
                )
            }
            next_parse_types = deepcopy(self._parse_types)
            native_dirty = False
            kv_dirty = False

            try:
                # 1. 平台总开关
                if "platform_switches" in payload:
                    raw_ps = payload["platform_switches"]
                    if not isinstance(raw_ps, Mapping):
                        raise SettingsValidationError("平台开关格式无效")
                    for key, val in raw_ps.items():
                        if key not in PLATFORM_BY_KEY or type(val) is not bool:
                            raise SettingsValidationError(f"无效的平台开关: {key}")
                        self.config["platform_switches"][key] = val
                        native_dirty = True

                # 2. 解析类型细项
                if "parse_types" in payload:
                    raw_pt = payload["parse_types"]
                    if not isinstance(raw_pt, Mapping):
                        raise SettingsValidationError("解析类型设置格式无效")
                    for pkey, feats in raw_pt.items():
                        meta = PLATFORM_BY_KEY.get(pkey)
                        if meta is None or not isinstance(feats, Mapping):
                            raise SettingsValidationError(f"无效的平台解析类型: {pkey}")
                        valid_keys = {pt.key for pt in meta.parse_types}
                        for fkey, enabled in feats.items():
                            if fkey not in valid_keys or type(enabled) is not bool:
                                raise SettingsValidationError(f"无效的解析类型项: {pkey}/{fkey}")
                            next_parse_types[pkey][fkey] = enabled
                            kv_dirty = True

                # 3. Cookies 写入与清空（自动兼容 JSON 数组/对象与标准 Header 字符串）
                new_cookies = payload.get("cookies", {})
                clear_cookies = payload.get("clear_cookies", [])
                if new_cookies:
                    from .cookie_manager import normalize_cookie_input

                    if not isinstance(new_cookies, Mapping):
                        raise SettingsValidationError("Cookie 格式无效")
                    for pkey, val in new_cookies.items():
                        meta = PLATFORM_BY_KEY.get(pkey)
                        if meta is None or not meta.cookie_key or not isinstance(val, str):
                            raise SettingsValidationError(f"无效的平台 Cookie: {pkey}")
                        try:
                            normalized, _, _ = normalize_cookie_input(val)
                        except ValueError as exc:
                            raise SettingsValidationError(f"{meta.name} Cookie 校验失败：{exc}") from None
                        if len(normalized) > MAX_COOKIE_LENGTH:
                            raise SettingsValidationError("整理后的 Cookie 超出长度上限")
                        self.config["cookies"][meta.cookie_key] = normalized
                        native_dirty = True
                if clear_cookies:
                    if not isinstance(clear_cookies, list):
                        raise SettingsValidationError("Cookie 清除列表格式无效")
                    for pkey in clear_cookies:
                        meta = PLATFORM_BY_KEY.get(str(pkey))
                        if meta is None or not meta.cookie_key:
                            raise SettingsValidationError(f"无效的 Cookie 清除项: {pkey}")
                        self.config["cookies"][meta.cookie_key] = ""
                        native_dirty = True

                # 4. GitHub Token（支持单 Token 兼容更新 + 多账号 Token 列表操作）
                if "github_tokens" in payload:
                    gh_payload = payload["github_tokens"]
                    if not isinstance(gh_payload, Mapping):
                        raise SettingsValidationError("GitHub Token 列表操作格式无效")
                    gh_items, gh_active, _ = self._get_github_token_state()
                    action = str(gh_payload.get("action", "") or "").strip()
                    if action == "upsert":
                        account = self._validate_github_account_str(gh_payload.get("account", ""))
                        token_val = self._validate_github_token_str(gh_payload.get("token", ""))
                        if not account:
                            raise SettingsValidationError("请填写 GitHub 账号名称")
                        if not token_val:
                            raise SettingsValidationError("请填写 GitHub Token")
                        orig_account = self._validate_github_account_str(
                            gh_payload.get("original_account", "")
                        )
                        target_key = orig_account or account
                        existing_idx = next(
                            (i for i, it in enumerate(gh_items) if it["account"] == target_key),
                            None,
                        )
                        if (
                            orig_account
                            and orig_account != account
                            and any(it["account"] == account for it in gh_items)
                        ):
                            raise SettingsValidationError(f"账号 {account} 已存在，请换一个名称")
                        if existing_idx is not None:
                            gh_items[existing_idx] = {"account": account, "token": token_val}
                            if gh_active == target_key:
                                gh_active = account
                        else:
                            if len(gh_items) >= MAX_GITHUB_TOKENS:
                                raise SettingsValidationError(
                                    f"最多只能保存 {MAX_GITHUB_TOKENS} 个 GitHub Token"
                                )
                            gh_items.append({"account": account, "token": token_val})
                        activate = gh_payload.get("activate")
                        if activate is True or not gh_active:
                            gh_active = account
                        self._write_github_token_state(gh_items, gh_active)
                        native_dirty = True
                    elif action == "select":
                        account = self._validate_github_account_str(gh_payload.get("account", ""))
                        if not account:
                            self._write_github_token_state(gh_items, "")
                        else:
                            if not any(it["account"] == account for it in gh_items):
                                raise SettingsValidationError(f"未找到 GitHub 账号：{account}")
                            self._write_github_token_state(gh_items, account)
                        native_dirty = True
                    elif action == "delete":
                        account = self._validate_github_account_str(gh_payload.get("account", ""))
                        next_items = [it for it in gh_items if it["account"] != account]
                        if len(next_items) == len(gh_items):
                            raise SettingsValidationError(f"未找到 GitHub 账号：{account}")
                        next_active = gh_active
                        if gh_active == account:
                            next_active = next_items[0]["account"] if next_items else ""
                        self._write_github_token_state(next_items, next_active)
                        native_dirty = True
                    else:
                        raise SettingsValidationError("不支持的 GitHub Token 列表操作")

                if "github_token" in payload:
                    clean_token = self._validate_github_token_str(payload["github_token"])
                    gh_items, gh_active, _ = self._get_github_token_state()
                    if not clean_token:
                        self._write_github_token_state(gh_items, "")
                    else:
                        if gh_active and any(it["account"] == gh_active for it in gh_items):
                            gh_items = [
                                {"account": it["account"], "token": clean_token}
                                if it["account"] == gh_active
                                else it
                                for it in gh_items
                            ]
                            self._write_github_token_state(gh_items, gh_active)
                        else:
                            matched = next(
                                (it for it in gh_items if it["token"] == clean_token), None
                            )
                            if matched is not None:
                                self._write_github_token_state(gh_items, matched["account"])
                            else:
                                fallback = "默认账号"
                                if any(it["account"] == fallback for it in gh_items):
                                    idx = 1
                                    while any(
                                        it["account"] == f"{fallback}_{idx}" for it in gh_items
                                    ):
                                        idx += 1
                                    fallback = f"{fallback}_{idx}"
                                gh_items.append({"account": fallback, "token": clean_token})
                                self._write_github_token_state(gh_items, fallback)
                    native_dirty = True

                # 5. 分组表单字段 (basic / video_analysis / network)
                if "section_settings" in payload:
                    raw_sec = payload["section_settings"]
                    if not isinstance(raw_sec, Mapping):
                        raise SettingsValidationError("分组设置格式无效")
                    for sec_name, fields in raw_sec.items():
                        if not isinstance(fields, Mapping):
                            raise SettingsValidationError("分组设置字段格式无效")
                        for fkey, raw_val in fields.items():
                            spec = ALL_FIELD_SPECS.get((sec_name, fkey))
                            if spec is None:
                                raise SettingsValidationError(f"未开放的配置字段: {sec_name}.{fkey}")
                            validated = self._validate_field_value(spec, raw_val)
                            if sec_name == "network" and fkey == "proxy_url":
                                validate_proxy_url(validated)
                                if not validated and any(
                                    self.platform_proxy_enabled(m.key)
                                    for m in PLATFORM_CATALOG
                                ):
                                    raise SettingsValidationError("请先关闭所有平台代理，再清空代理地址")
                            self.config[sec_name][fkey] = validated
                            native_dirty = True

                # 6. 平台代理开关
                if "proxy_switches" in payload:
                    raw_px = payload["proxy_switches"]
                    if not isinstance(raw_px, Mapping):
                        raise SettingsValidationError("平台代理开关格式无效")
                    proxy_url = str(self.config["network"].get("proxy_url", "") or "").strip()
                    for pkey, enabled in raw_px.items():
                        if pkey not in PLATFORM_BY_KEY or type(enabled) is not bool:
                            raise SettingsValidationError(f"无效的平台代理开关: {pkey}")
                        if enabled:
                            if not proxy_url:
                                raise SettingsValidationError("请先填写代理地址，再启用平台代理")
                            validate_proxy_url(proxy_url)
                        self.config["proxy_switches"][pkey] = enabled
                        native_dirty = True

                next_revision = self._revision + 1
                if native_dirty:
                    await self._save_native_config()
                if kv_dirty or native_dirty:
                    await self.write_store(
                        FEATURES_KV_KEY,
                        {
                            "revision": next_revision,
                            "parse_types": next_parse_types,
                        },
                    )
                self._parse_types = next_parse_types
                self._revision = next_revision
                self.runtime_config.replace_parse_types(next_parse_types)
                if self.on_changed:
                    try:
                        self.on_changed()
                    except Exception as exc:
                        logger.debug(f"[链接前置解析] 配置热更新回调异常: {exc}")
                return self.snapshot()
            except Exception:
                # 失败回滚内存配置
                for sec_name, old_val in backup_config.items():
                    self.config[sec_name] = old_val
                raise

    @staticmethod
    def _validate_field_value(spec: dict[str, Any], value: Any) -> Any:
        kind = spec["type"]
        if kind == "bool":
            if type(value) is not bool:
                raise SettingsValidationError(f"{spec['label']} 必须是开关值")
            return value
        if kind == "int":
            if type(value) is not int:
                raise SettingsValidationError(f"{spec['label']} 必须是整数")
            if spec.get("min") is not None and value < spec["min"]:
                raise SettingsValidationError(f"{spec['label']} 不能小于 {spec['min']}")
            if spec.get("max") is not None and value > spec["max"]:
                raise SettingsValidationError(f"{spec['label']} 不能大于 {spec['max']}")
            return value
        if kind == "float":
            if type(value) not in (int, float):
                raise SettingsValidationError(f"{spec['label']} 必须是数字")
            num = float(value)
            if spec.get("min") is not None and num < spec["min"]:
                raise SettingsValidationError(f"{spec['label']} 不能小于 {spec['min']}")
            if spec.get("max") is not None and num > spec["max"]:
                raise SettingsValidationError(f"{spec['label']} 不能大于 {spec['max']}")
            return num
        if not isinstance(value, str) or "\x00" in value:
            raise SettingsValidationError(f"{spec['label']} 内容格式无效")
        options = spec.get("options")
        if options and value not in options:
            raise SettingsValidationError(f"{spec['label']} 选项无效")
        if kind != "text":
            if any(c in value for c in "\r\n"):
                raise SettingsValidationError(f"{spec['label']} 不能包含换行")
            return value.strip()
        if len(value) > 32768:
            raise SettingsValidationError(f"{spec['label']} 内容过长")
        return value

    async def _save_native_config(self) -> None:
        save_async = getattr(self.config, "save_config_async", None)
        if callable(save_async):
            await save_async()
            return
        save_sync = getattr(self.config, "save_config", None)
        if callable(save_sync):
            await asyncio.to_thread(save_sync)
