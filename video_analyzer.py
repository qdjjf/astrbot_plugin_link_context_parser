from __future__ import annotations

import asyncio
import base64
import json
import os
import time
import urllib.parse
from pathlib import Path
from typing import Any

import aiohttp

from astrbot.api import logger
from astrbot.core.utils.astrbot_path import get_astrbot_data_path


class VideoAnalyzer:
    """视频下载与 Gemini 视频理解器，支持留空自动回退读取 qq_tools 配置。"""

    DEFAULT_API_URL = "https://generativelanguage.googleapis.com"
    DEFAULT_MODEL_ID = "gemini-2.5-flash"
    DEFAULT_PROMPT = (
        "请详细、客观地描述这段视频的内容，包括主要画面变化、人物动作、文字/字幕、"
        "语音或旁白核心信息以及整体情绪氛围，便于聊天时直接理解并回应。"
    )

    def __init__(self, context: Any, video_config: dict[str, Any]):
        self.context = context
        self.video_config = video_config or {}

    def _load_qq_tools_video_config(self) -> dict[str, Any]:
        # 1. 优先读取内存中已加载的 astrbot_plugin_qq_tools 实例配置
        try:
            star_meta = self.context.get_registered_star("astrbot_plugin_qq_tools")
            if star_meta and getattr(star_meta, "star_cls", None) is not None:
                star_cfg = getattr(star_meta.star_cls, "config", None)
                if isinstance(star_cfg, dict):
                    gcfg = star_cfg.get("gemini_video_config")
                    if isinstance(gcfg, dict):
                        return dict(gcfg)
        except Exception as exc:
            logger.debug(f"[链接前置解析] 从运行中 qq_tools 读取视频配置失败: {exc}")

        # 2. 回退读取磁盘配置文件（同时兼容相对路径与插件自身位置推算的 data 目录）
        candidate_paths = [
            Path(get_astrbot_data_path()) / "config" / "astrbot_plugin_qq_tools_config.json",
            Path(__file__).resolve().parents[2] / "config" / "astrbot_plugin_qq_tools_config.json",
        ]
        for cfg_path in candidate_paths:
            try:
                if cfg_path.is_file():
                    raw = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
                    if isinstance(raw, dict) and isinstance(
                        raw.get("gemini_video_config"), dict
                    ):
                        return dict(raw["gemini_video_config"])
            except Exception as exc:
                logger.debug(f"[链接前置解析] 从磁盘读取 qq_tools 配置失败: {exc}")
        return {}

    def resolve_runtime_config(self) -> dict[str, Any]:
        own = self.video_config or {}
        fallback = self._load_qq_tools_video_config()

        def pick_str(key: str, default: str = "", fallback_key: str | None = None) -> str:
            val = str(own.get(key, "") or "").strip()
            if val:
                return val
            fb = str(fallback.get(fallback_key or key, "") or "").strip()
            return fb or default

        def pick_num(
            key: str, default: float, fallback_key: str | None = None
        ) -> float:
            raw_own = own.get(key, 0)
            try:
                num_own = float(raw_own or 0)
            except (TypeError, ValueError):
                num_own = 0.0
            if num_own > 0:
                return num_own
            raw_fb = fallback.get(fallback_key or key, 0)
            try:
                num_fb = float(raw_fb or 0)
            except (TypeError, ValueError):
                num_fb = 0.0
            return num_fb if num_fb > 0 else default

        api_url = pick_str("api_url", self.DEFAULT_API_URL).rstrip("/")
        api_key = pick_str("api_key", "")
        model_id = pick_str("model_id", self.DEFAULT_MODEL_ID)
        upload_mode = pick_str("upload_mode", "file_api")
        if upload_mode not in ("file_api", "inline_base64"):
            upload_mode = "file_api"
        size_limit_mb = pick_num("size_limit_mb", 50.0, fallback_key="size_limit")
        timeout = int(pick_num("timeout", 120, fallback_key="timeout"))
        prompt = pick_str("prompt", self.DEFAULT_PROMPT)
        return {
            "enable": bool(own.get("enable", True)),
            "api_url": api_url,
            "api_key": api_key,
            "model_id": model_id,
            "upload_mode": upload_mode,
            "size_limit_mb": size_limit_mb,
            "timeout": timeout,
            "prompt": prompt,
        }

    @staticmethod
    def _normalize_api_base(api_url: str) -> str:
        base = (api_url or "").strip().rstrip("/")
        # 兼容中转站填了 .../v1 或 .../v1beta 的情况
        if base.endswith("/v1beta"):
            base = base[:-7]
        elif base.endswith("/v1"):
            base = base[:-3]
        return base.rstrip("/")

    @staticmethod
    def _build_generate_headers(api_base: str, api_key: str) -> dict[str, str]:
        """构建 generateContent 请求头。

        Google 官方接口仅接受 URL ?key= 或 x-goog-api-key，若携带 Authorization: Bearer <api_key>
        会触发 OAuth2 校验并返回 HTTP 401；自定义中转站则可能需要 Bearer 鉴权。
        """
        host = (urllib.parse.urlparse(api_base).hostname or "").lower()
        if host == "generativelanguage.googleapis.com" or host.endswith(".googleapis.com"):
            return {"x-goog-api-key": api_key}
        return {"Authorization": f"Bearer {api_key}"}

    @staticmethod
    def _get_mime_type(file_path: str) -> str:
        ext = os.path.splitext(file_path)[1].lower()
        return {
            ".mp4": "video/mp4",
            ".avi": "video/x-msvideo",
            ".mkv": "video/x-matroska",
            ".mov": "video/quicktime",
            ".wmv": "video/x-ms-wmv",
            ".flv": "video/x-flv",
            ".webm": "video/webm",
            ".m4v": "video/x-m4v",
            ".mpeg": "video/mpeg",
            ".mpg": "video/mpeg",
            ".3gp": "video/3gpp",
        }.get(ext, "video/mp4")

    @staticmethod
    def _guess_extension(video_url: str, content_type: str = "") -> str:
        try:
            path_ext = os.path.splitext(urllib.parse.urlparse(video_url).path)[1].lower()
            if path_ext in {".mp4", ".mov", ".webm", ".mkv", ".m4v", ".flv", ".3gp"}:
                return path_ext
        except Exception:
            pass
        ct = (content_type or "").split(";", 1)[0].strip().lower()
        if "webm" in ct:
            return ".webm"
        if "quicktime" in ct:
            return ".mov"
        if "matroska" in ct:
            return ".mkv"
        return ".mp4"

    async def analyze_video_url(
        self,
        video_url: str,
        *,
        headers: dict[str, str] | None = None,
        metadata_hint: str = "",
        proxy: str | None = None,
    ) -> tuple[str | None, str | None]:
        """下载远程视频并调用 Gemini 接口生成视频内容描述。

        返回: (description_text, error_reason)
        """
        cfg = self.resolve_runtime_config()
        if not cfg["enable"]:
            return None, "视频理解已在配置中关闭"
        if not cfg["api_key"]:
            return None, "未配置视频理解 API Key（本插件与 qq_tools 均未找到）"
        if not video_url or not video_url.startswith(("http://", "https://")):
            return None, "无有效视频直链"

        temp_dir = Path(get_astrbot_data_path()) / "link_context_parser" / "temp_videos"
        temp_dir.mkdir(parents=True, exist_ok=True)
        local_path: Path | None = None

        try:
            local_path, dl_err = await self._download_video(
                video_url,
                temp_dir=temp_dir,
                headers=headers or {},
                size_limit_mb=cfg["size_limit_mb"],
                timeout=min(cfg["timeout"], 120),
                proxy=proxy,
            )
            if dl_err or local_path is None:
                return None, dl_err or "视频下载失败"

            prompt = cfg["prompt"]
            if metadata_hint:
                prompt = (
                    f"{metadata_hint}\n\n{prompt}\n"
                    "(请结合视频真实画面与声音进行描述，以上元信息仅供参考)"
                )

            api_base = self._normalize_api_base(cfg["api_url"])
            file_mb = local_path.stat().st_size / 1024 / 1024
            if cfg["upload_mode"] == "file_api":
                text, err = await self._process_with_file_api(
                    api_base=api_base,
                    api_key=cfg["api_key"],
                    model_id=cfg["model_id"],
                    file_path=str(local_path),
                    prompt=prompt,
                    timeout=cfg["timeout"],
                )
                # 某些中转站不支持 File API（或单次上传链路出错），按体积阈值自动回退 inline_base64
                if err and file_mb <= 50.0 and any(
                    marker in err
                    for marker in (
                        "File API 初始化失败",
                        "File API 上传失败",
                        "未获取到上传URL",
                    )
                ):
                    logger.info(
                        f"[链接前置解析] File API 失败({err[:120]})，自动回退 inline_base64 ({file_mb:.2f}MB)"
                    )
                    text, err = await self._process_with_inline_base64(
                        api_base=api_base,
                        api_key=cfg["api_key"],
                        model_id=cfg["model_id"],
                        file_path=str(local_path),
                        prompt=prompt,
                        timeout=cfg["timeout"],
                    )
                return text, err
            return await self._process_with_inline_base64(
                api_base=api_base,
                api_key=cfg["api_key"],
                model_id=cfg["model_id"],
                file_path=str(local_path),
                prompt=prompt,
                timeout=cfg["timeout"],
            )
        finally:
            if local_path and local_path.exists():
                try:
                    local_path.unlink(missing_ok=True)
                except OSError:
                    pass

    async def _download_video(
        self,
        video_url: str,
        *,
        temp_dir: Path,
        headers: dict[str, str],
        size_limit_mb: float,
        timeout: int,
        proxy: str | None = None,
    ) -> tuple[Path | None, str | None]:
        req_headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/128.0.0.0 Safari/537.36"
            ),
            "Accept": "*/*",
        }
        for k, v in headers.items():
            if k and v is not None:
                req_headers[str(k)] = str(v)

        max_bytes = int(size_limit_mb * 1024 * 1024) if size_limit_mb > 0 else 0
        target_path: Path | None = None
        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=timeout)
            ) as session:
                async with session.get(
                    video_url,
                    headers=req_headers,
                    allow_redirects=True,
                    proxy=proxy or None,
                ) as resp:
                    if resp.status != 200:
                        return None, f"视频下载失败（HTTP {resp.status}）"
                    content_length = resp.headers.get("Content-Length", "")
                    if max_bytes and content_length.isdigit() and int(content_length) > max_bytes:
                        size_mb = int(content_length) / 1024 / 1024
                        return (
                            None,
                            f"视频体积 {size_mb:.1f}MB 超过上限 {size_limit_mb:.0f}MB",
                        )
                    ext = self._guess_extension(
                        str(resp.url), resp.headers.get("Content-Type", "")
                    )
                    target_path = temp_dir / f"vid_{int(time.time() * 1000)}_{os.getpid()}{ext}"
                    downloaded = 0
                    with target_path.open("wb") as f:
                        async for chunk in resp.content.iter_chunked(65536):
                            if not chunk:
                                continue
                            downloaded += len(chunk)
                            if max_bytes and downloaded > max_bytes:
                                f.close()
                                target_path.unlink(missing_ok=True)
                                return (
                                    None,
                                    f"视频下载体积超过上限 {size_limit_mb:.0f}MB",
                                )
                            f.write(chunk)
                    if downloaded == 0:
                        target_path.unlink(missing_ok=True)
                        return None, "下载到的视频内容为空"
                    logger.info(
                        f"[链接前置解析] 视频下载完成: {target_path.name} ({downloaded / 1024 / 1024:.2f}MB)"
                    )
                    return target_path, None
        except TimeoutError:
            if target_path and target_path.exists():
                target_path.unlink(missing_ok=True)
            return None, f"视频下载超时（{timeout}s）"
        except Exception as exc:
            if target_path and target_path.exists():
                target_path.unlink(missing_ok=True)
            return None, f"视频下载异常: {type(exc).__name__}: {exc}"

    @staticmethod
    def _parse_generate_response(resp_text: str) -> tuple[str | None, str | None]:
        try:
            result = json.loads(resp_text)
        except json.JSONDecodeError as exc:
            return None, f"Gemini 响应 JSON 解析失败: {exc}"

        if "promptFeedback" in result:
            block_reason = result["promptFeedback"].get("blockReason")
            if block_reason:
                return None, f"视频内容被安全策略拦截: {block_reason}"

        candidates = result.get("candidates") or []
        if not candidates:
            return None, f"Gemini 未返回有效候选结果: {resp_text[:200]}"

        candidate = candidates[0]
        finish_reason = candidate.get("finishReason", "")
        if finish_reason in ("SAFETY", "RECITATION"):
            return None, f"视频理解结果被拦截 ({finish_reason})"

        parts = (candidate.get("content") or {}).get("parts") or []
        texts = [str(p.get("text", "")).strip() for p in parts if isinstance(p, dict) and p.get("text")]
        joined = "\n".join(t for t in texts if t).strip()
        if not joined:
            return None, "Gemini 返回了空描述"
        return joined, None

    async def _process_with_file_api(
        self,
        *,
        api_base: str,
        api_key: str,
        model_id: str,
        file_path: str,
        prompt: str,
        timeout: int,
    ) -> tuple[str | None, str | None]:
        file_size = os.path.getsize(file_path)
        mime_type = self._get_mime_type(file_path)
        display_name = os.path.basename(file_path)
        uploaded_file_name = ""
        uploaded_file_uri = ""

        try:
            async with aiohttp.ClientSession() as session:
                init_url = f"{api_base}/upload/v1beta/files?key={api_key}"
                init_headers = {
                    **self._build_generate_headers(api_base, api_key),
                    "X-Goog-Upload-Protocol": "resumable",
                    "X-Goog-Upload-Command": "start",
                    "X-Goog-Upload-Header-Content-Length": str(file_size),
                    "X-Goog-Upload-Header-Content-Type": mime_type,
                    "Content-Type": "application/json",
                }
                init_body = json.dumps({"file": {"display_name": display_name}})

                async with session.post(
                    init_url,
                    headers=init_headers,
                    data=init_body,
                    timeout=aiohttp.ClientTimeout(total=min(60, timeout)),
                ) as resp:
                    if resp.status != 200:
                        txt = await resp.text()
                        return None, f"File API 初始化失败（HTTP状态码: {resp.status}）: {txt[:200]}"
                    upload_url = resp.headers.get("X-Goog-Upload-URL") or resp.headers.get(
                        "x-goog-upload-url"
                    )
                    if not upload_url:
                        return None, "File API 未获取到上传URL"

                file_data = await asyncio.to_thread(Path(file_path).read_bytes)
                upload_headers = {
                    "Content-Length": str(file_size),
                    "X-Goog-Upload-Offset": "0",
                    "X-Goog-Upload-Command": "upload, finalize",
                }
                async with session.post(
                    upload_url,
                    headers=upload_headers,
                    data=file_data,
                    timeout=aiohttp.ClientTimeout(total=timeout),
                ) as resp:
                    resp_text = await resp.text()
                    if resp.status != 200:
                        return None, f"File API 上传失败（HTTP {resp.status}）: {resp_text[:200]}"
                    upload_result = json.loads(resp_text)
                    file_info = upload_result.get("file") or {}
                    uploaded_file_name = str(file_info.get("name") or "")
                    uploaded_file_uri = str(file_info.get("uri") or "")
                    file_state = str(file_info.get("state") or "")

                if uploaded_file_name and file_state != "ACTIVE":
                    waited = 0
                    interval = 3
                    while waited < timeout:
                        check_url = f"{api_base}/v1beta/{uploaded_file_name}?key={api_key}"
                        try:
                            async with session.get(
                                check_url,
                                headers=self._build_generate_headers(api_base, api_key),
                                timeout=aiohttp.ClientTimeout(total=30),
                            ) as resp:
                                if resp.status == 200:
                                    st = await resp.json()
                                    state = str(st.get("state") or "")
                                    if state == "ACTIVE":
                                        break
                                    if state == "FAILED":
                                        return None, f"Gemini 视频文件处理失败: {st.get('error')}"
                        except Exception as exc:
                            logger.debug(f"[链接前置解析] 查询视频状态异常: {exc}")
                        await asyncio.sleep(interval)
                        waited += interval
                    else:
                        return None, f"等待 Gemini 处理视频超时（{timeout}s）"

                generate_url = (
                    f"{api_base}/v1beta/models/{model_id}:generateContent?key={api_key}"
                )
                payload = {
                    "contents": [
                        {
                            "parts": [
                                {"text": prompt},
                                {
                                    "file_data": {
                                        "mime_type": mime_type,
                                        "file_uri": uploaded_file_uri,
                                    }
                                },
                            ]
                        }
                    ]
                }
                async with session.post(
                    generate_url,
                    json=payload,
                    headers=self._build_generate_headers(api_base, api_key),
                    timeout=aiohttp.ClientTimeout(total=timeout),
                ) as resp:
                    resp_text = await resp.text()
                    if resp.status != 200:
                        return None, f"Gemini 视频理解请求失败（HTTP {resp.status}）: {resp_text[:240]}"
                    return self._parse_generate_response(resp_text)
        except TimeoutError:
            return None, f"Gemini 视频理解超时（{timeout}s）"
        except Exception as exc:
            return None, f"Gemini 视频理解异常: {type(exc).__name__}: {exc}"
        finally:
            if uploaded_file_name:
                try:
                    del_url = f"{api_base}/v1beta/{uploaded_file_name}?key={api_key}"
                    async with aiohttp.ClientSession() as s:
                        await s.delete(
                            del_url,
                            headers=self._build_generate_headers(api_base, api_key),
                            timeout=aiohttp.ClientTimeout(total=10),
                        )
                except Exception:
                    pass

    async def _process_with_inline_base64(
        self,
        *,
        api_base: str,
        api_key: str,
        model_id: str,
        file_path: str,
        prompt: str,
        timeout: int,
    ) -> tuple[str | None, str | None]:
        try:
            raw_bytes = await asyncio.to_thread(Path(file_path).read_bytes)
            b64_data = base64.b64encode(raw_bytes).decode("ascii")
        except Exception as exc:
            return None, f"读取或编码视频失败: {exc}"

        generate_url = f"{api_base}/v1beta/models/{model_id}:generateContent?key={api_key}"
        mime_type = self._get_mime_type(file_path)
        payload = {
            "contents": [
                {
                    "parts": [
                        {"text": prompt},
                        {
                            "inline_data": {
                                "mime_type": mime_type,
                                "data": b64_data,
                            }
                        },
                    ]
                }
            ]
        }
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    generate_url,
                    json=payload,
                    headers=self._build_generate_headers(api_base, api_key),
                    timeout=aiohttp.ClientTimeout(total=timeout),
                ) as resp:
                    resp_text = await resp.text()
                    if resp.status != 200:
                        return None, f"Gemini 内联视频请求失败（HTTP {resp.status}）: {resp_text[:240]}"
                    return self._parse_generate_response(resp_text)
        except TimeoutError:
            return None, f"Gemini 内联视频理解超时（{timeout}s）"
        except Exception as exc:
            return None, f"Gemini 内联视频理解异常: {type(exc).__name__}: {exc}"
