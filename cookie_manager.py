from __future__ import annotations

import asyncio
import json
import os
import time
from dataclasses import dataclass, field
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from astrbot.api import logger

from .settings_service import PLATFORM_BY_KEY, LinkContextSettingsService

MAX_RAW_COOKIE_INPUT_LENGTH = 262144
MAX_NORMALIZED_COOKIE_LENGTH = 16384


def _is_safe_cookie_token(value: str) -> bool:
    return bool(value) and not any(ch in value for ch in "\r\n\x00;")


def _is_safe_cookie_value(value: str) -> bool:
    return not any(ch in value for ch in "\r\n\x00;")


def _strip_optional_cookie_prefix(text: str) -> str:
    stripped = text.strip()
    if stripped.lower().startswith("cookie:"):
        return stripped[7:].strip()
    return stripped


def _extract_pairs_from_json_obj(data: Any) -> list[tuple[str, str]]:
    """支持常见浏览器插件导出的 Cookie JSON 格式：
    1. Cookie-Editor / EditThisCookie / Playwright 数组: [{"name": "...", "value": "..."}, ...]
    2. 包装对象: {"cookies": [...]} 或 {"cookie": [...]} 或 {"data": [...]}
    3. 简单键值字典: {"SESSDATA": "...", "bili_jct": "..."}
    """
    if isinstance(data, dict):
        for wrapper_key in ("cookies", "cookie", "items", "data"):
            wrapped = data.get(wrapper_key)
            if isinstance(wrapped, list):
                return _extract_pairs_from_json_obj(wrapped)
            if isinstance(wrapped, str) and wrapped.strip():
                return parse_cookie_pairs(wrapped)
        pairs: list[tuple[str, str]] = []
        for k, v in data.items():
            if not isinstance(k, str):
                continue
            name = k.strip()
            if not name or v is None or isinstance(v, (dict, list)):
                continue
            val = str(v).strip()
            if _is_safe_cookie_token(name) and _is_safe_cookie_value(val):
                pairs.append((name, val))
        return pairs

    if isinstance(data, list):
        pairs = []
        for item in data:
            if not isinstance(item, dict):
                continue
            raw_name = item.get("name") or item.get("key") or item.get("Name")
            raw_val = item.get("value")
            if raw_val is None and "Value" in item:
                raw_val = item.get("Value")
            if not isinstance(raw_name, str) or raw_val is None:
                continue
            name = raw_name.strip()
            val = str(raw_val).strip()
            if _is_safe_cookie_token(name) and _is_safe_cookie_value(val):
                pairs.append((name, val))
        return pairs

    return []


def parse_cookie_pairs(raw: str) -> list[tuple[str, str]]:
    """将 Cookie Header 字符串或 JSON 文本解析为有序 (name, value) 列表。"""
    text = _strip_optional_cookie_prefix(str(raw or ""))
    if not text:
        return []

    if text[0] in "[{":
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            parsed = None
        if parsed is not None:
            return _extract_pairs_from_json_obj(parsed)

    # 兼容多行 key=value 或分号分隔的 Header 字符串
    normalized_lines = text.replace("\r\n", "\n").replace("\r", "\n")
    segments: list[str] = []
    for line in normalized_lines.split("\n"):
        line = line.strip()
        if not line:
            continue
        if line.lower().startswith("cookie:"):
            line = line[7:].strip()
        segments.extend(line.split(";"))

    pairs: list[tuple[str, str]] = []
    for seg in segments:
        seg = seg.strip()
        if "=" not in seg:
            continue
        name, val = seg.split("=", 1)
        name = name.strip()
        val = val.strip()
        if _is_safe_cookie_token(name) and _is_safe_cookie_value(val):
            pairs.append((name, val))
    return pairs


def normalize_cookie_input(raw: str) -> tuple[str, bool, int]:
    """清洗并标准化 Cookie 输入（自动兼容 JSON 与标准 Header 字符串）。

    返回: (normalized_header, was_json, item_count)
    若输入非空但无法解析出任何有效键值对，抛出 ValueError。
    """
    if not isinstance(raw, str):
        raise ValueError("Cookie 必须是文本内容")
    if "\x00" in raw:
        raise ValueError("Cookie 包含非法空字符")
    if len(raw) > MAX_RAW_COOKIE_INPUT_LENGTH:
        raise ValueError("Cookie 内容过长，请确认只粘贴了单个平台的 Cookies")

    stripped = _strip_optional_cookie_prefix(raw)
    if not stripped:
        return "", False, 0

    was_json = False
    if stripped[0] in "[{":
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise ValueError(f"检测到 JSON 开头但解析失败: {exc.msg}") from None
        was_json = True
        pairs = _extract_pairs_from_json_obj(parsed)
        if not pairs:
            raise ValueError(
                "JSON 中未识别到有效的 Cookie 字段（支持 Cookie-Editor 数组或键值对对象）"
            )
    else:
        pairs = parse_cookie_pairs(stripped)
        if not pairs:
            raise ValueError("未识别到有效的 Cookie 键值对（格式应为 key=value; ... 或 JSON）")

    # 同名项保留最后一次出现的值，同时维持原顺序
    dedup: dict[str, str] = {}
    for name, val in pairs:
        dedup[name] = val

    header = "; ".join(f"{k}={v}" for k, v in dedup.items())
    if len(header) > MAX_NORMALIZED_COOKIE_LENGTH:
        raise ValueError("整理后的 Cookie 超出长度上限（16384 字符）")
    return header, was_json, len(dedup)


def merge_cookie_updates(
    existing_header: str,
    updates: dict[str, str],
) -> tuple[str, list[str]]:
    """将服务端新下发的 Cookie 字段合并回现有 Cookie 字符串。

    仅覆盖有实际变化且非空的新字段，不删除原有未涉及的字段。
    返回: (merged_header, changed_keys)
    """
    ordered: dict[str, str] = {}
    for name, val in parse_cookie_pairs(existing_header):
        ordered[name] = val

    changed: list[str] = []
    for raw_k, raw_v in updates.items():
        k = str(raw_k or "").strip()
        v = str(raw_v or "").strip()
        if not k or not v or v.lower() in {"deleted", "expired", '""', "''"}:
            continue
        if not (_is_safe_cookie_token(k) and _is_safe_cookie_value(v)):
            continue
        if ordered.get(k) != v:
            ordered[k] = v
            changed.append(k)

    merged = "; ".join(f"{k}={v}" for k, v in ordered.items())
    if len(merged) > MAX_NORMALIZED_COOKIE_LENGTH:
        return existing_header, []
    return merged, changed


@dataclass(frozen=True)
class KeepaliveTarget:
    platform_key: str
    url: str
    referer: str
    extra_headers: dict[str, str] = field(default_factory=dict)
    browser_url: str = ""
    cookie_domains: tuple[str, ...] = ()


DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/132.0.0.0 Safari/537.36"
)

KEEPALIVE_TARGETS: dict[str, KeepaliveTarget] = {
    "bilibili": KeepaliveTarget(
        platform_key="bilibili",
        url="https://api.bilibili.com/x/web-interface/nav",
        referer="https://www.bilibili.com/",
        browser_url="https://www.bilibili.com/",
        cookie_domains=(".bilibili.com",),
    ),
    "douyin": KeepaliveTarget(
        platform_key="douyin",
        url="https://www.douyin.com/",
        referer="https://www.douyin.com/",
        browser_url="https://www.douyin.com/",
        cookie_domains=(".douyin.com",),
    ),
    "redbook": KeepaliveTarget(
        platform_key="redbook",
        url="https://www.xiaohongshu.com/explore",
        referer="https://www.xiaohongshu.com/",
        browser_url="https://www.xiaohongshu.com/explore",
        cookie_domains=(".xiaohongshu.com",),
    ),
    "tieba": KeepaliveTarget(
        platform_key="tieba",
        url="https://tieba.baidu.com/f/user/json_userinfo",
        referer="https://tieba.baidu.com/",
        browser_url="https://tieba.baidu.com/",
        cookie_domains=(".baidu.com", ".tieba.baidu.com"),
    ),
    "weibo": KeepaliveTarget(
        platform_key="weibo",
        url="https://weibo.com/ajax/statuses/mymblog?uid=0&page=1",
        referer="https://weibo.com/",
        extra_headers={"X-Requested-With": "XMLHttpRequest"},
        browser_url="https://weibo.com/",
        cookie_domains=(".weibo.com",),
    ),
    "wechat": KeepaliveTarget(
        platform_key="wechat",
        url="https://yuanbao.tencent.com/",
        referer="https://yuanbao.tencent.com/",
        browser_url="https://yuanbao.tencent.com/chat",
        cookie_domains=(".yuanbao.tencent.com", ".tencent.com"),
    ),
    "xiaoheihe": KeepaliveTarget(
        platform_key="xiaoheihe",
        url="https://www.xiaoheihe.cn/",
        referer="https://www.xiaoheihe.cn/",
        browser_url="https://www.xiaoheihe.cn/",
        cookie_domains=(".xiaoheihe.cn",),
    ),
    "zhihu": KeepaliveTarget(
        platform_key="zhihu",
        url="https://www.zhihu.com/api/v4/me",
        referer="https://www.zhihu.com/",
        browser_url="https://www.zhihu.com/",
        cookie_domains=(".zhihu.com",),
    ),
    "lofter": KeepaliveTarget(
        platform_key="lofter",
        url="https://www.lofter.com/",
        referer="https://www.lofter.com/",
        browser_url="https://www.lofter.com/",
        cookie_domains=(".lofter.com",),
    ),
    "ao3": KeepaliveTarget(
        platform_key="ao3",
        url="https://archiveofourown.org/",
        referer="https://archiveofourown.org/",
        browser_url="https://archiveofourown.org/",
        cookie_domains=(".archiveofourown.org", "archiveofourown.org"),
    ),
    "netease_music": KeepaliveTarget(
        platform_key="netease_music",
        url="https://music.163.com/",
        referer="https://music.163.com/",
        browser_url="https://music.163.com/",
        cookie_domains=(".music.163.com", ".163.com"),
    ),
    "qq_music": KeepaliveTarget(
        platform_key="qq_music",
        url="https://y.qq.com/",
        referer="https://y.qq.com/",
        browser_url="https://y.qq.com/",
        cookie_domains=(".y.qq.com", ".qq.com"),
    ),
}


def extract_set_cookie_updates(response: httpx.Response) -> dict[str, str]:
    """从 HTTP 响应头 Set-Cookie（含重定向链路）提取未过期的最新 Cookie 字段。"""
    updates: dict[str, str] = {}
    responses = [*list(response.history or []), response]
    for resp in responses:
        raw_headers = resp.headers.get_list("set-cookie")
        for header_line in raw_headers:
            sc = SimpleCookie()
            try:
                sc.load(header_line)
            except Exception:
                # 回退简单分割提取首段 name=value
                first_part = header_line.split(";", 1)[0].strip()
                if "=" in first_part:
                    k, v = first_part.split("=", 1)
                    k, v = k.strip(), v.strip()
                    if k and v and "max-age=0" not in header_line.lower():
                        updates[k] = v
                continue
            for name, morsel in sc.items():
                max_age = str(morsel.get("max-age") or "").strip()
                if max_age in {"0", "-1"} or (
                    max_age.lstrip("-").isdigit() and int(max_age) <= 0
                ):
                    continue
                val = str(morsel.value or "").strip()
                if name and val:
                    updates[name] = val
    return updates


class CookieKeepaliveManager:
    """定时访问已配置 Cookie 的平台并回写 Set-Cookie 续期字段。"""

    def __init__(self, settings: LinkContextSettingsService):
        self.settings = settings
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._run_lock = asyncio.Lock()
        self._last_report: dict[str, dict[str, Any]] = {}

    def get_status_snapshot(self) -> dict[str, dict[str, Any]]:
        return dict(self._last_report)

    def start(self) -> None:
        self.stop()
        if not bool(
            self.settings.get_section_value("network", "cookie_keepalive_enable", True)
        ):
            return
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._loop(), name="link_parser_cookie_keepalive")

    def stop(self) -> None:
        if self._task is not None and not self._task.done():
            self._stop_event.set()
            self._task.cancel()
        self._task = None

    def restart(self) -> None:
        self.start()

    def _interval_seconds(self) -> float:
        hours = float(
            self.settings.get_section_value("network", "cookie_keepalive_hours", 6.0)
            or 6.0
        )
        hours = max(0.5, min(168.0, hours))
        return hours * 3600.0

    async def _loop(self) -> None:
        try:
            # 启动后稍作延迟再跑第一轮，避免阻塞插件加载峰值
            await asyncio.wait_for(self._stop_event.wait(), timeout=45.0)
            return
        except TimeoutError:
            pass
        except asyncio.CancelledError:
            return

        while not self._stop_event.is_set():
            try:
                if bool(
                    self.settings.get_section_value(
                        "network", "cookie_keepalive_enable", True
                    )
                ):
                    await self.run_once()
            except asyncio.CancelledError:
                return
            except Exception as exc:
                logger.warning(
                    f"[链接前置解析] Cookie 定时保活巡检异常: {type(exc).__name__}: {exc}"
                )

            try:
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=self._interval_seconds()
                )
                return
            except TimeoutError:
                continue
            except asyncio.CancelledError:
                return

    async def run_once(self, *, platform_key: str | None = None) -> dict[str, dict[str, Any]]:
        """立即对全部（或单个）已配置 Cookie 的平台执行一次访问保活与字段合并。"""
        async with self._run_lock:
            results: dict[str, dict[str, Any]] = {}
            targets = (
                [KEEPALIVE_TARGETS[platform_key]]
                if platform_key and platform_key in KEEPALIVE_TARGETS
                else list(KEEPALIVE_TARGETS.values())
            )
            proxy_url = str(
                self.settings.get_section_value("network", "proxy_url", "") or ""
            ).strip()
            timeout_sec = max(
                5.0,
                min(
                    30.0,
                    float(
                        self.settings.get_section_value(
                            "network", "request_timeout_seconds", 30
                        )
                        or 30
                    ),
                ),
            )

            for target in targets:
                pkey = target.platform_key
                raw_cookie = self.settings.get_cookie(pkey)
                if not raw_cookie:
                    continue

                # 兼容如果配置里直接手填了 JSON 字符串，保活前也顺手标准化
                try:
                    cookie_header, was_json, _ = normalize_cookie_input(raw_cookie)
                except ValueError:
                    results[pkey] = {
                        "ok": False,
                        "status": "invalid_format",
                        "message": "Cookie 格式无法识别",
                        "updated_fields": [],
                        "checked_at": int(time.time()),
                    }
                    self._last_report[pkey] = results[pkey]
                    continue

                use_proxy = (
                    proxy_url
                    if proxy_url and self.settings.platform_proxy_enabled(pkey)
                    else None
                )
                use_browser = bool(
                    self.settings.get_section_value(
                        "network", "cookie_keepalive_browser_enable", True
                    )
                )
                entry = await self._probe_single(
                    target,
                    cookie_header,
                    was_json=was_json,
                    proxy_url=use_proxy,
                    timeout_sec=timeout_sec,
                    use_browser=use_browser,
                )
                results[pkey] = entry
                self._last_report[pkey] = entry

            return results

    async def _probe_with_browser(
        self,
        target: KeepaliveTarget,
        cookie_header: str,
        *,
        proxy_url: str | None,
        timeout_sec: float,
    ) -> tuple[bool, dict[str, str], str]:
        """使用本机 Playwright 无头浏览器注入旧 Cookie 访问平台，采集刷新后的最新 Cookie。

        返回: (browser_used, cookie_updates, note)
        """
        from .browser_manager import ensure_headless_browser

        auto_install = bool(
            self.settings.get_section_value("network", "auto_install_browser", True)
        )
        ready, launch_kwargs = await ensure_headless_browser(auto_install=auto_install)
        if not ready:
            return False, {}, "playwright_unavailable"

        try:
            from playwright.async_api import async_playwright
        except Exception:
            return False, {}, "playwright_unavailable"

        nav_url = target.browser_url or target.url
        parsed_url = urlsplit(nav_url)
        default_domain = parsed_url.hostname or ""
        primary_domain = (
            target.cookie_domains[0] if target.cookie_domains else default_domain
        )

        pairs = parse_cookie_pairs(cookie_header)
        if not pairs or not primary_domain:
            return False, {}, "no_cookies"

        pw_cookies: list[dict[str, Any]] = []
        extra_yb_uid = ""
        extra_yb_token = ""
        for k, v in pairs:
            if target.platform_key == "wechat" and k == "yb_user_id":
                extra_yb_uid = v
            elif target.platform_key == "wechat" and k == "yb_token":
                extra_yb_token = v
            pw_cookies.append(
                {
                    "name": k,
                    "value": v,
                    "domain": primary_domain,
                    "path": "/",
                }
            )

        context_kwargs: dict[str, Any] = {
            "user_agent": DEFAULT_UA,
            "locale": "zh-CN",
            "ignore_https_errors": True,
        }
        if proxy_url:
            context_kwargs["proxy"] = {"server": proxy_url}

        updates: dict[str, str] = {}
        try:
            async with async_playwright() as p:
                browser = await p.chromium.launch(**launch_kwargs)
                try:
                    context = await browser.new_context(**context_kwargs)
                    await context.add_cookies(pw_cookies)
                    page = await context.new_page()

                    # 元宝类 SPA 需要先在同源写入 localStorage 再刷新以维持登录态
                    if target.platform_key == "wechat" and (extra_yb_uid or extra_yb_token):
                        await page.add_init_script(
                            f"""() => {{
                                try {{
                                    if ({json.dumps(extra_yb_uid)}) localStorage.setItem('userId', {json.dumps(extra_yb_uid)});
                                    if ({json.dumps(extra_yb_token)}) localStorage.setItem('token', {json.dumps(extra_yb_token)});
                                }} catch (e) {{}}
                            }}"""
                        )

                    nav_timeout_ms = int(max(12.0, min(40.0, timeout_sec)) * 1000)
                    try:
                        await page.goto(
                            nav_url,
                            wait_until="domcontentloaded",
                            timeout=nav_timeout_ms,
                        )
                    except Exception:
                        pass
                    # 等待页面脚本触发静默续期 / token 刷新请求
                    await page.wait_for_timeout(3500)

                    allowed_suffixes = tuple(
                        d.lstrip(".").lower()
                        for d in (target.cookie_domains or (default_domain,))
                        if d
                    )
                    jar_cookies = await context.cookies()
                    for item in jar_cookies:
                        cdom = str(item.get("domain") or "").lstrip(".").lower()
                        if allowed_suffixes and not any(
                            cdom == sfx or cdom.endswith(f".{sfx}")
                            for sfx in allowed_suffixes
                        ):
                            continue
                        cname = str(item.get("name") or "").strip()
                        cval = str(item.get("value") or "").strip()
                        if (
                            cname
                            and cval
                            and _is_safe_cookie_token(cname)
                            and _is_safe_cookie_value(cval)
                        ):
                            updates[cname] = cval

                    if target.platform_key == "wechat":
                        try:
                            ls_tokens = await page.evaluate(
                                """() => {
                                    const res = {};
                                    try {
                                        for (let i = 0; i < localStorage.length; i++) {
                                            const k = localStorage.key(i);
                                            if (k) res[k] = localStorage.getItem(k);
                                        }
                                    } catch (e) {}
                                    return res;
                                }"""
                            )
                            if isinstance(ls_tokens, dict):
                                for lk, lv in ls_tokens.items():
                                    if not isinstance(lv, str) or not lv.strip():
                                        continue
                                    low = lk.lower()
                                    if low in {"userid", "user_id", "hy_user", "yb_user_id"} and _is_safe_cookie_value(lv):
                                        updates["yb_user_id"] = lv.strip()
                                    elif low in {"token", "hy_token", "yb_token", "accesstoken"} and _is_safe_cookie_value(lv):
                                        updates["yb_token"] = lv.strip()
                        except Exception:
                            pass
                finally:
                    await browser.close()
            return True, updates, "ok"
        except Exception as exc:
            logger.debug(
                f"[链接前置解析] {target.platform_key} 无头浏览器保活回退 HTTP: {type(exc).__name__}: {exc}"
            )
            return False, {}, f"{type(exc).__name__}"

    async def _refresh_qq_music_musickey(
        self,
        cookie_header: str,
        *,
        proxy_url: str | None,
        timeout_sec: float,
    ) -> dict[str, str]:
        """调用 QQ 音乐 music.login.LoginServer.Login 主动续签 72 小时有效期的 qm_keyst / qqmusic_key。"""
        pairs = dict(parse_cookie_pairs(cookie_header))
        uin_raw = str(pairs.get("uin") or pairs.get("p_uin") or "").strip()
        uin = "".join(ch for ch in uin_raw if ch.isdigit()).lstrip("0")
        is_wx = bool(pairs.get("wxrefresh_token") and pairs.get("wxopenid")) and not bool(
            pairs.get("psrf_qqrefresh_token")
        )
        openid = str(pairs.get("wxopenid") if is_wx else pairs.get("psrf_qqopenid") or "").strip()
        refresh_token = str(
            pairs.get("wxrefresh_token") if is_wx else pairs.get("psrf_qqrefresh_token") or ""
        ).strip()
        access_token = str(pairs.get("psrf_qqaccess_token") or "").strip()
        musickey = str(pairs.get("qm_keyst") or pairs.get("qqmusic_key") or "").strip()
        if not uin or not openid or not refresh_token:
            return {}

        # 若距上次创建不足 24 小时且 musickey 存在，无需每次保活都强行换 key
        ct_raw = str(pairs.get("psrf_musickey_createtime") or "").strip()
        if musickey and ct_raw.isdigit() and (time.time() - int(ct_raw)) < 86400:
            return {}

        payload = {
            "comm": {
                "ct": 24,
                "cv": 0,
                "uin": uin,
                "format": "json",
                "inCharset": "utf-8",
                "outCharset": "utf-8",
                "platform": "yqq.json",
                "g_tk": 5381,
                "authst": musickey,
                "qq": uin,
                "tmeLoginType": 1 if is_wx else 2,
            },
            "req_0": {
                "module": "music.login.LoginServer",
                "method": "Login",
                "param": {
                    "openid": openid,
                    "access_token": access_token,
                    "refresh_token": refresh_token,
                    "musicid": int(uin),
                    "musickey": musickey,
                    "refresh_key": "",
                    "loginMode": 1 if is_wx else 2,
                },
            },
        }
        client_kwargs: dict[str, Any] = {
            "timeout": httpx.Timeout(timeout_sec),
            "follow_redirects": True,
        }
        if proxy_url:
            client_kwargs["proxy"] = proxy_url
        try:
            async with httpx.AsyncClient(**client_kwargs) as client:
                resp = await client.post(
                    "https://u.y.qq.com/cgi-bin/musicu.fcg",
                    json=payload,
                    headers={
                        "User-Agent": DEFAULT_UA,
                        "Referer": "https://y.qq.com/",
                        "Origin": "https://y.qq.com",
                        "Cookie": cookie_header,
                    },
                )
            data = ((resp.json() or {}).get("req_0") or {}).get("data") or {}
            new_key = str(data.get("musickey") or "").strip()
            if not new_key:
                return {}
            updates: dict[str, str] = {
                "qm_keyst": new_key,
                "qqmusic_key": new_key,
                "psrf_musickey_createtime": str(int(data.get("musickeyCreateTime") or int(time.time()))),
            }
            if data.get("refresh_token"):
                updates["wxrefresh_token" if is_wx else "psrf_qqrefresh_token"] = str(data["refresh_token"])
            if data.get("access_token") and not is_wx:
                updates["psrf_qqaccess_token"] = str(data["access_token"])
            if data.get("encryptUin"):
                updates["euin"] = str(data["encryptUin"])
            return updates
        except Exception as exc:
            logger.debug(f"[链接前置解析] QQ 音乐 musickey 主动续签失败: {type(exc).__name__}: {exc}")
            return {}

    async def _probe_single(
        self,
        target: KeepaliveTarget,
        cookie_header: str,
        *,
        was_json: bool,
        proxy_url: str | None,
        timeout_sec: float,
        use_browser: bool = True,
    ) -> dict[str, Any]:
        pkey = target.platform_key
        meta = PLATFORM_BY_KEY.get(pkey)
        display_name = meta.name if meta else pkey
        now_ts = int(time.time())

        effective_cookie = cookie_header
        api_changed: list[str] = []
        if pkey == "qq_music":
            qq_updates = await self._refresh_qq_music_musickey(
                effective_cookie,
                proxy_url=proxy_url,
                timeout_sec=timeout_sec,
            )
            if qq_updates:
                effective_cookie, api_changed = merge_cookie_updates(
                    effective_cookie, qq_updates
                )

        browser_used = False
        browser_updates: dict[str, str] = {}
        if use_browser:
            browser_used, browser_updates, _ = await self._probe_with_browser(
                target,
                effective_cookie,
                proxy_url=proxy_url,
                timeout_sec=timeout_sec,
            )

        browser_changed: list[str] = []
        if browser_updates:
            effective_cookie, browser_changed = merge_cookie_updates(
                effective_cookie, browser_updates
            )
        browser_changed = list(dict.fromkeys([*api_changed, *browser_changed]))

        headers = {
            "User-Agent": DEFAULT_UA,
            "Accept": "application/json, text/html, */*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Referer": target.referer,
            "Cookie": effective_cookie,
            **target.extra_headers,
        }

        client_kwargs: dict[str, Any] = {
            "timeout": httpx.Timeout(timeout_sec),
            "follow_redirects": True,
        }
        if proxy_url:
            client_kwargs["proxy"] = proxy_url

        try:
            async with httpx.AsyncClient(**client_kwargs) as client:
                resp = await client.get(target.url, headers=headers)
        except Exception as exc:
            if browser_used and browser_changed:
                try:
                    await self.settings.set_cookie_internal(pkey, effective_cookie)
                    return {
                        "ok": True,
                        "status": "updated",
                        "message": f"浏览器保活成功，已刷新 {len(browser_changed)} 个字段",
                        "updated_fields": browser_changed,
                        "checked_at": now_ts,
                    }
                except Exception:
                    pass
            logger.debug(
                f"[链接前置解析] {display_name} Cookie 保活请求失败: {type(exc).__name__}: {exc}"
            )
            return {
                "ok": False,
                "status": "network_error",
                "message": f"访问失败: {type(exc).__name__}",
                "updated_fields": [],
                "checked_at": now_ts,
            }

        auth_expired = self._detect_expired(pkey, resp)
        http_updates = extract_set_cookie_updates(resp)
        merged_cookie, http_changed = merge_cookie_updates(effective_cookie, http_updates)
        changed_keys = list(dict.fromkeys([*browser_changed, *http_changed]))

        persisted = False
        if (changed_keys or was_json) and not auth_expired:
            try:
                await self.settings.set_cookie_internal(pkey, merged_cookie)
                persisted = True
            except Exception as exc:
                logger.warning(
                    f"[链接前置解析] 回写 {display_name} 保活 Cookie 失败: {exc}"
                )

        if auth_expired:
            logger.warning(
                f"[链接前置解析] 定时巡检发现 {display_name} Cookie 可能已失效 (HTTP {resp.status_code})"
            )
            return {
                "ok": False,
                "status": "expired",
                "http_status": resp.status_code,
                "message": f"登录态可能已失效（HTTP {resp.status_code}），建议重新粘贴或扫码登录",
                "updated_fields": [],
                "checked_at": now_ts,
            }

        mode_label = "浏览器" if browser_used else "HTTP"
        if changed_keys and persisted:
            logger.info(
                f"[链接前置解析] {display_name} {mode_label}保活成功，已更新 {len(changed_keys)} 个字段: {', '.join(changed_keys[:6])}"
            )
            msg = f"{mode_label}保活成功，已刷新 {len(changed_keys)} 个字段"
        elif was_json and persisted:
            msg = f"已自动标准化 JSON 并完成{mode_label}保活"
        else:
            logger.debug(
                f"[链接前置解析] {display_name} {mode_label}保活完成（HTTP {resp.status_code}，无新下发字段）"
            )
            msg = f"{mode_label}保活正常（HTTP {resp.status_code}）"

        return {
            "ok": True,
            "status": "updated" if changed_keys else "alive",
            "http_status": resp.status_code,
            "message": msg,
            "updated_fields": changed_keys,
            "checked_at": now_ts,
        }

    @staticmethod
    def _detect_expired(platform_key: str, resp: httpx.Response) -> bool:
        if resp.status_code in {401, 403}:
            return True
        try:
            ctype = (resp.headers.get("content-type") or "").lower()
            if "json" in ctype:
                payload = resp.json()
                if isinstance(payload, dict):
                    if platform_key == "bilibili":
                        data = payload.get("data")
                        if payload.get("code") == -101 or (
                            isinstance(data, dict) and data.get("isLogin") is False
                        ):
                            return True
                    elif platform_key == "zhihu":
                        if "error" in payload and not payload.get("id"):
                            return True
                    elif platform_key == "tieba":
                        if payload.get("no") not in (0, None) and not payload.get("data"):
                            return True
        except Exception:
            pass
        return False
