"""QQ 语音直传 LLM 音频转码与上下文注入模块。

职责：
1. 从入站事件（含直接发送的 Record 与引用消息中的 Record）提取 QQ 原始语音；
2. 将 QQ 常见的 SILK / AMR / OGG / WAV 等音频转为指定格式（优先 mp3，支持 wav）；
3. 支持自动探测本机 ffmpeg / imageio-ffmpeg / silk-python(pysilk) / pilk，并在缺失时自动按需安装；
4. 独立保存到插件数据目录并持久化保留足够生命周期，避免 AstrBot 事件级临时文件清理或消息防抖动插件重构事件时丢失；
5. 通过 `on_llm_request` 把转换后的音频以 `AudioURLPart`（或写入 `req.audio_urls`）精准交付给多模态 LLM。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import shutil
import subprocess
import sys
import time
import wave
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from urllib.request import url2pathname

import aiohttp

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent
from astrbot.api.message_components import Record, Reply
from astrbot.core.utils.astrbot_path import get_astrbot_data_path

SUPPORTED_OUTPUT_FORMATS = ("mp3", "wav")
_FORMAT_MIME_TYPES = {
    "mp3": "audio/mpeg",
    "wav": "audio/wav",
}
_PYSILK_SUPPORTED_RATES = frozenset({8000, 12000, 16000, 24000, 32000, 48000})

_PIP_INSTALL_LOCK = asyncio.Lock()
_PIP_INSTALL_ATTEMPTED: dict[str, bool] = {}


@dataclass(slots=True)
class ConvertedVoiceAudio:
    """单条已完成转码的 QQ 语音产物。"""

    audio_path: str
    output_format: str
    mime_type: str
    base64_data: str
    size_bytes: int
    source_desc: str = ""
    from_reply: bool = False

    def to_data_url(self) -> str:
        return f"data:{self.mime_type};base64,{self.base64_data}"


def _voice_cache_dir() -> Path:
    cache_dir = (
        Path(get_astrbot_data_path())
        / "plugin_data"
        / "astrbot_plugin_link_context_parser"
        / "voice_cache"
    )
    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir


def _detect_audio_magic(data: bytes) -> str:
    head = (data or b"")[:64]
    if not head:
        return ""
    if head.startswith((b"#!SILK_V3", b"\x02#!SILK_V3", b"\x03#!SILK_V3")):
        return "silk"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "wav"
    if head.startswith(b"ID3") or (
        len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0
    ):
        return "mp3"
    if head.startswith(b"#!AMR"):
        return "amr"
    if head.startswith(b"OggS"):
        return "ogg"
    if head.startswith(b"fLaC"):
        return "flac"
    if len(head) >= 8 and head[4:8] == b"ftyp":
        return "m4a"
    return ""


async def _ensure_pip_package(import_name: str, pip_spec: str) -> bool:
    """检测并在缺失时自动 pip 安装指定 Python 依赖包。"""
    try:
        __import__(import_name)
        return True
    except Exception:
        pass

    async with _PIP_INSTALL_LOCK:
        try:
            __import__(import_name)
            return True
        except Exception:
            pass

        if _PIP_INSTALL_ATTEMPTED.get(pip_spec):
            return False
        _PIP_INSTALL_ATTEMPTED[pip_spec] = True

        logger.info(f"[链接前置解析·语音直传] 未检测到 {import_name}，尝试自动安装 {pip_spec} ...")
        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "pip",
                "install",
                "--no-input",
                pip_spec,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=240.0)
            if proc.returncode == 0:
                logger.info(f"[链接前置解析·语音直传] {pip_spec} 自动安装成功")
                try:
                    __import__(import_name)
                    return True
                except Exception:
                    return True
            logger.warning(
                f"[链接前置解析·语音直传] 自动安装 {pip_spec} 失败 (code={proc.returncode}): "
                f"{stderr.decode('utf-8', errors='replace')[:300]}"
            )
        except Exception as exc:
            logger.warning(
                f"[链接前置解析·语音直传] 自动安装 {pip_spec} 异常: {type(exc).__name__}: {exc}"
            )
    return False


def _find_ffmpeg_binary() -> str | None:
    """优先查找系统 ffmpeg，其次查找 imageio-ffmpeg 内置二进制。"""
    found = shutil.which("ffmpeg")
    if found and os.path.isfile(found):
        return found

    for candidate in ("/usr/bin/ffmpeg", "/usr/local/bin/ffmpeg", "/opt/homebrew/bin/ffmpeg"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate

    try:
        import imageio_ffmpeg  # type: ignore

        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and os.path.isfile(exe):
            return exe
    except Exception:
        pass

    return None


async def ensure_ffmpeg_binary(*, auto_install: bool = True) -> str | None:
    """确保可用 ffmpeg 可执行路径；系统缺失时自动安装 imageio-ffmpeg 提供内置二进制。"""
    exe = _find_ffmpeg_binary()
    if exe:
        return exe
    if not auto_install:
        return None
    if await _ensure_pip_package("imageio_ffmpeg", "imageio-ffmpeg>=0.5.1"):
        return _find_ffmpeg_binary()
    return None


async def ensure_silk_decoder(*, auto_install: bool = True) -> bool:
    """确保至少存在一种 SILK 解码库（pysilk / pilk）。"""
    for mod in ("pysilk", "pilk"):
        try:
            __import__(mod)
            return True
        except Exception:
            pass
    if not auto_install:
        return False
    if await _ensure_pip_package("pysilk", "silk-python>=0.2.6"):
        return True
    return await _ensure_pip_package("pilk", "pilk>=0.2.4")


def _decode_silk_bytes_to_wav_file(
    silk_bytes: bytes,
    output_wav_path: Path,
    *,
    sample_rate: int = 24000,
) -> Path:
    """使用 pysilk 或 pilk 将腾讯 SILK 字节流解码为单声道 16-bit PCM WAV。"""
    if sample_rate not in _PYSILK_SUPPORTED_RATES:
        sample_rate = 24000

    # 优先尝试 pysilk（AstrBot 原生依赖 silk-python）
    try:
        import pysilk  # type: ignore

        payload = silk_bytes
        if payload.startswith((b"\x02#!SILK_V3", b"\x03#!SILK_V3")):
            payload = payload[1:]
        input_io = BytesIO(payload)
        output_io = BytesIO()
        pysilk.decode(input_io, output_io, sample_rate)
        output_io.seek(0)
        pcm_data = output_io.read()
        if not pcm_data:
            raise ValueError("pysilk 解码结果为空")
        with wave.open(str(output_wav_path), "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(sample_rate)
            wav.writeframes(pcm_data)
        return output_wav_path
    except ImportError:
        pass
    except Exception as exc:
        logger.debug(f"[链接前置解析·语音直传] pysilk 解码失败，尝试 pilk: {exc}")

    # 备选 pilk
    try:
        import pilk  # type: ignore

        tmp_silk = output_wav_path.with_suffix(".silk")
        tmp_pcm = output_wav_path.with_suffix(".pcm")
        try:
            tmp_silk.write_bytes(silk_bytes)
            pilk.decode(str(tmp_silk), str(tmp_pcm))
            pcm_data = tmp_pcm.read_bytes()
            if not pcm_data:
                raise ValueError("pilk 解码结果为空")
            with wave.open(str(output_wav_path), "wb") as wav:
                wav.setnchannels(1)
                wav.setsampwidth(2)
                wav.setframerate(sample_rate)
                wav.writeframes(pcm_data)
            return output_wav_path
        finally:
            tmp_silk.unlink(missing_ok=True)
            tmp_pcm.unlink(missing_ok=True)
    except ImportError as exc:
        raise RuntimeError(
            "未安装 silk-python 或 pilk，无法解码 QQ SILK 语音，请安装 silk-python>=0.2.6"
        ) from exc


def _decode_file_uri(uri: str) -> str:
    parsed = urlparse(uri)
    raw_path = url2pathname(parsed.path or "")
    if parsed.netloc and parsed.netloc not in ("", "localhost"):
        return f"//{parsed.netloc}{raw_path}"
    return raw_path


class VoiceDirectConverter:
    """QQ 语音提取、转码（MP3 / WAV）与上下文暂存协调器。"""

    def __init__(self, *, max_cache_age_hours: float = 24.0):
        self.max_cache_age_hours = max(1.0, float(max_cache_age_hours))
        # 按会话暂存待注入 LLM 的音频（支持私聊防抖合并多条语音，也支持群聊单条直传）
        self._pending_by_session: dict[str, list[tuple[float, ConvertedVoiceAudio]]] = {}
        self._last_cleanup_ts = 0.0

    @staticmethod
    def _normalize_format(fmt: str | None) -> str:
        val = str(fmt or "mp3").strip().lower().lstrip(".")
        return val if val in SUPPORTED_OUTPUT_FORMATS else "mp3"

    @staticmethod
    def extract_record_components(
        event: AstrMessageEvent,
        *,
        include_reply: bool = True,
    ) -> list[tuple[Record, bool, dict[str, Any]]]:
        """从事件中提取所有 Record 组件，返回 [(record, from_reply, raw_record_data), ...]。"""
        results: list[tuple[Record, bool, dict[str, Any]]] = []
        raw_records: list[dict[str, Any]] = []
        raw_msg = getattr(getattr(event, "message_obj", None), "raw_message", None)
        if isinstance(raw_msg, dict) and isinstance(raw_msg.get("message"), list):
            for seg in raw_msg["message"]:
                if isinstance(seg, dict) and seg.get("type") == "record":
                    data = seg.get("data")
                    raw_records.append(dict(data) if isinstance(data, dict) else {})

        raw_idx = 0
        msg_chain = event.get_messages() or []
        for comp in msg_chain:
            if isinstance(comp, Record):
                raw_data = raw_records[raw_idx] if raw_idx < len(raw_records) else {}
                raw_idx += 1
                results.append((comp, False, raw_data))
            elif include_reply and isinstance(comp, Reply) and getattr(comp, "chain", None):
                for rcomp in comp.chain or []:
                    if isinstance(rcomp, Record):
                        results.append((rcomp, True, {}))
        return results

    async def _fetch_via_onebot_get_record(
        self,
        event: AstrMessageEvent,
        file_ref: str,
        target_format: str,
    ) -> bytes | None:
        """若协议端（NapCat / SnowLuma / Lagrange）支持 get_record，优先尝试拉取转码后文件。"""
        bot = getattr(event, "bot", None)
        api = getattr(bot, "api", None)
        call_action = getattr(api, "call_action", None)
        if not callable(call_action) or not file_ref:
            return None

        for fmt in (target_format, "wav"):
            try:
                ret = await call_action("get_record", file=file_ref, out_format=fmt)
            except Exception as exc:
                logger.debug(f"[链接前置解析·语音直传] get_record({fmt}) 跳过: {exc}")
                continue
            if not isinstance(ret, dict):
                continue

            b64_val = ret.get("base64")
            if isinstance(b64_val, str) and b64_val.strip():
                try:
                    raw = base64.b64decode(b64_val.strip())
                    if raw:
                        return raw
                except Exception:
                    pass

            for key in ("file", "path", "url"):
                val = ret.get(key)
                if not isinstance(val, str) or not val.strip():
                    continue
                fetched = await self._read_source_bytes(val.strip())
                if fetched:
                    return fetched
        return None

    async def _read_source_bytes(self, ref: str) -> bytes | None:
        """从本地路径、file:// URI、HTTP(S) URL、base64:// 或 data URI 读取音频原始字节。"""
        if not ref:
            return None
        s = ref.strip()
        if not s:
            return None

        if s.startswith("data:"):
            comma = s.find(",")
            if comma > 0:
                payload = s[comma + 1 :]
                try:
                    return base64.b64decode(payload)
                except Exception:
                    return None

        if s.startswith("base64://"):
            try:
                return base64.b64decode(s[len("base64://") :])
            except Exception:
                return None

        if s.lower().startswith("file://"):
            local = Path(_decode_file_uri(s))
            if local.is_file():
                return await asyncio.to_thread(local.read_bytes)
            return None

        if s.lower().startswith(("http://", "https://")):
            try:
                timeout = aiohttp.ClientTimeout(total=30)
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.get(s) as resp:
                        if resp.status == 200:
                            data = await resp.read()
                            if data:
                                return data
            except Exception as exc:
                logger.debug(f"[链接前置解析·语音直传] 下载语音 URL 失败: {exc}")
            return None

        try:
            local = Path(s)
            if local.is_file():
                return await asyncio.to_thread(local.read_bytes)
        except OSError:
            pass
        return None

    async def _extract_raw_audio_bytes(
        self,
        event: AstrMessageEvent,
        record: Record,
        raw_data: dict[str, Any],
        target_format: str,
    ) -> tuple[bytes | None, str]:
        """按可靠性顺序提取 QQ 语音原始字节。"""
        # 1. 直接读取 Record 上的本地路径 / URL / base64（PreProcessStage 通常已提前落盘为 wav）
        candidates: list[tuple[str, str]] = []
        for label, val in (
            ("record.path", getattr(record, "path", None)),
            ("record.file", getattr(record, "file", None)),
            ("record.url", getattr(record, "url", None)),
            ("raw.path", raw_data.get("path")),
            ("raw.url", raw_data.get("url")),
            ("raw.file", raw_data.get("file")),
        ):
            if isinstance(val, str) and val.strip():
                candidates.append((label, val.strip()))

        seen: set[str] = set()
        for label, ref in candidates:
            if ref in seen:
                continue
            seen.add(ref)
            data = await self._read_source_bytes(ref)
            if data:
                return data, label

        # 2. 调用 AstrBot Record 自带转换
        try:
            b64_data = await record.convert_to_base64()
            if b64_data:
                raw = base64.b64decode(b64_data)
                if raw:
                    return raw, "record.convert_to_base64"
        except Exception as exc:
            logger.debug(f"[链接前置解析·语音直传] record.convert_to_base64 跳过: {exc}")

        try:
            fpath = await record.convert_to_file_path()
            if fpath:
                data = await self._read_source_bytes(fpath)
                if data:
                    return data, "record.convert_to_file_path"
        except Exception as exc:
            logger.debug(f"[链接前置解析·语音直传] record.convert_to_file_path 跳过: {exc}")

        # 3. 兜底调用 OneBot get_record（SnowLuma / NapCat）
        onebot_file = (
            str(raw_data.get("file") or "").strip()
            or str(getattr(record, "file", "") or "").strip()
        )
        if onebot_file:
            data = await self._fetch_via_onebot_get_record(event, onebot_file, target_format)
            if data:
                return data, "onebot.get_record"

        return None, ""

    async def extract_reply_records_via_onebot(
        self,
        event: AstrMessageEvent,
    ) -> list[tuple[Record, bool, dict[str, Any]]]:
        """当 Reply.chain 未展开时，通过 OneBot get_msg 补查被引用消息里是否包含 record 段。"""
        bot = getattr(event, "bot", None)
        api = getattr(bot, "api", None)
        call_action = getattr(api, "call_action", None)
        if not callable(call_action):
            return []

        results: list[tuple[Record, bool, dict[str, Any]]] = []
        for comp in event.get_messages() or []:
            if not isinstance(comp, Reply):
                continue
            if getattr(comp, "chain", None) and any(
                isinstance(c, Record) for c in (comp.chain or [])
            ):
                continue
            reply_id = getattr(comp, "id", None)
            if not reply_id:
                continue
            try:
                orig = await call_action("get_msg", message_id=reply_id)
            except Exception as exc:
                logger.debug(f"[链接前置解析·语音直传] get_msg 补查引用语音跳过: {exc}")
                continue
            if not isinstance(orig, dict):
                continue
            segments = orig.get("message")
            if not isinstance(segments, list):
                continue
            for seg in segments:
                if not isinstance(seg, dict) or seg.get("type") != "record":
                    continue
                data = seg.get("data")
                raw_data = dict(data) if isinstance(data, dict) else {}
                rec_file = str(raw_data.get("file") or raw_data.get("url") or "").strip()
                if not rec_file:
                    continue
                rec = Record(file=rec_file, url=str(raw_data.get("url") or ""))
                if isinstance(raw_data.get("path"), str) and raw_data["path"].strip():
                    rec.path = raw_data["path"].strip()
                results.append((rec, True, raw_data))
        return results

    async def _transcode_with_ffmpeg(
        self,
        input_path: Path,
        output_path: Path,
        target_format: str,
        *,
        bitrate_kbps: int = 64,
        auto_install_deps: bool = True,
    ) -> Path:
        ffmpeg_exe = await ensure_ffmpeg_binary(auto_install=auto_install_deps)
        if not ffmpeg_exe:
            raise RuntimeError("未检测到 ffmpeg，且未能自动安装 imageio-ffmpeg")

        args = [ffmpeg_exe, "-y", "-hide_banner", "-loglevel", "error", "-i", str(input_path)]
        if target_format == "mp3":
            kbps = max(24, min(320, int(bitrate_kbps or 64)))
            args.extend(["-vn", "-ac", "1", "-ar", "24000", "-c:a", "libmp3lame", "-b:a", f"{kbps}k"])
        else:
            args.extend(["-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le"])
        args.append(str(output_path))

        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=45.0)
        if proc.returncode != 0 or not output_path.is_file() or output_path.stat().st_size == 0:
            output_path.unlink(missing_ok=True)
            err_text = (stderr or b"").decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"ffmpeg 转码失败 (code={proc.returncode}): {err_text[:240]}")
        return output_path

    async def convert_record(
        self,
        event: AstrMessageEvent,
        record: Record,
        *,
        raw_data: dict[str, Any] | None = None,
        from_reply: bool = False,
        output_format: str = "mp3",
        bitrate_kbps: int = 64,
        max_size_mb: float = 15.0,
        auto_install_deps: bool = True,
    ) -> ConvertedVoiceAudio:
        """将单条 QQ Record 转为目标格式（mp3 / wav）并落盘缓存。"""
        target_fmt = self._normalize_format(output_format)
        raw_bytes, source_desc = await self._extract_raw_audio_bytes(
            event, record, raw_data or {}, target_fmt
        )
        if not raw_bytes:
            raise RuntimeError("无法获取 QQ 语音原始音频数据")

        max_bytes = max(1, int(float(max_size_mb or 15.0) * 1024 * 1024))
        if len(raw_bytes) > max_bytes:
            raise RuntimeError(
                f"原始语音文件过大（{len(raw_bytes) / (1024 * 1024):.1f}MB > {max_size_mb}MB）"
            )

        detected = _detect_audio_magic(raw_bytes)
        cache_dir = _voice_cache_dir()
        digest = hashlib.sha256(raw_bytes).hexdigest()[:16]
        stamp = f"{int(time.time() * 1000)}_{digest}"
        final_path = cache_dir / f"qq_voice_{stamp}.{target_fmt}"
        temp_paths: list[Path] = []

        try:
            if detected == target_fmt:
                await asyncio.to_thread(final_path.write_bytes, raw_bytes)
            else:
                work_input: Path
                if detected == "silk":
                    await ensure_silk_decoder(auto_install=auto_install_deps)
                    decoded_wav = cache_dir / f"tmp_silk_{stamp}.wav"
                    temp_paths.append(decoded_wav)
                    await asyncio.to_thread(
                        _decode_silk_bytes_to_wav_file, raw_bytes, decoded_wav
                    )
                    if target_fmt == "wav":
                        await asyncio.to_thread(decoded_wav.replace, final_path)
                        temp_paths.remove(decoded_wav)
                        work_input = final_path
                    else:
                        work_input = decoded_wav
                else:
                    src_ext = f".{detected}" if detected else ".bin"
                    src_tmp = cache_dir / f"tmp_src_{stamp}{src_ext}"
                    temp_paths.append(src_tmp)
                    await asyncio.to_thread(src_tmp.write_bytes, raw_bytes)
                    work_input = src_tmp

                if work_input != final_path:
                    try:
                        await self._transcode_with_ffmpeg(
                            work_input,
                            final_path,
                            target_fmt,
                            bitrate_kbps=bitrate_kbps,
                            auto_install_deps=auto_install_deps,
                        )
                    except Exception as ffmpeg_exc:
                        # 若目标为 mp3 但本机缺少 ffmpeg 且已成功解出 wav，优雅回退 wav
                        if target_fmt == "mp3" and work_input.suffix.lower() == ".wav" and work_input.is_file():
                            logger.warning(
                                f"[链接前置解析·语音直传] mp3 编码不可用，自动回退为 wav 直传: {ffmpeg_exc}"
                            )
                            target_fmt = "wav"
                            final_path = cache_dir / f"qq_voice_{stamp}.wav"
                            await asyncio.to_thread(shutil.copyfile, work_input, final_path)
                        else:
                            raise
        finally:
            for p in temp_paths:
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    pass

        out_bytes = await asyncio.to_thread(final_path.read_bytes)
        if not out_bytes:
            final_path.unlink(missing_ok=True)
            raise RuntimeError("转换后的音频文件为空")
        if len(out_bytes) > max_bytes:
            final_path.unlink(missing_ok=True)
            raise RuntimeError(
                f"转码后语音文件超过大小上限（{len(out_bytes) / (1024 * 1024):.1f}MB > {max_size_mb}MB）"
            )

        self._maybe_cleanup_cache()
        return ConvertedVoiceAudio(
            audio_path=str(final_path.resolve()),
            output_format=target_fmt,
            mime_type=_FORMAT_MIME_TYPES.get(target_fmt, "audio/mpeg"),
            base64_data=base64.b64encode(out_bytes).decode("ascii"),
            size_bytes=len(out_bytes),
            source_desc=source_desc,
            from_reply=from_reply,
        )

    def enqueue_for_session(self, uid: str, items: list[ConvertedVoiceAudio]) -> None:
        """将当前会话转换好的语音暂存起来，供随后 on_llm_request 注入。"""
        if not uid or not items:
            return
        now = time.monotonic()
        bucket = self._pending_by_session.setdefault(uid, [])
        # 清理超过 180 秒未消费的陈旧语音，避免跨轮误注入
        bucket[:] = [(ts, item) for ts, item in bucket if now - ts <= 180.0]
        for item in items:
            bucket.append((now, item))

    def pop_for_session(self, uid: str) -> list[ConvertedVoiceAudio]:
        """取出并清空当前会话所有待注入的语音。"""
        if not uid:
            return []
        raw = self._pending_by_session.pop(uid, [])
        now = time.monotonic()
        return [item for ts, item in raw if now - ts <= 180.0]

    def _maybe_cleanup_cache(self) -> None:
        now = time.time()
        if now - self._last_cleanup_ts < 1800:
            return
        self._last_cleanup_ts = now
        cutoff = now - self.max_cache_age_hours * 3600.0
        cache_dir = _voice_cache_dir()
        try:
            for p in cache_dir.iterdir():
                if not p.is_file():
                    continue
                try:
                    if p.stat().st_mtime < cutoff:
                        p.unlink(missing_ok=True)
                except OSError:
                    pass
        except OSError:
            pass
