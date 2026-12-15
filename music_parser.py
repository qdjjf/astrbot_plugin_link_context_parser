from __future__ import annotations

import asyncio
import base64
import html
import json
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlsplit

import aiohttp
from bs4 import BeautifulSoup

from astrbot.api import logger


@dataclass
class MusicParseResult:
    platform: str  # netease_music | qq_music | apple_music | spotify | kuwo_music | kugou_music
    display_name: str
    parse_type: str = "song"  # song | album | playlist | dj_program
    title: str = ""
    author: str = ""
    album: str = ""
    text: str = ""
    images: list[str] = field(default_factory=list)
    source_url: str = ""
    error: str = ""


class MusicParser:
    """多平台音乐链接与 QQ 音乐分享卡片解析器。

    支持：
    - 网易云音乐 (music.163.com / y.music.163.com / 163cn.tv / 163cn.link): 单曲、歌单、专辑、播客/电台节目
    - QQ 音乐 (y.qq.com / c.y.qq.com / c6.y.qq.com / i.y.qq.com): 单曲、歌单、专辑
    - Apple Music (music.apple.com): 单曲、专辑
    - Spotify (open.spotify.com / spotify.link): 单曲、专辑、歌单
    - 酷我音乐 (kuwo.cn / m.kuwo.cn): 单曲
    - 酷狗音乐 (kugou.com / m.kugou.com / t1.kugou.com): 单曲
    """

    URL_PATTERN = re.compile(r"https?://[^\s<>\"'\]\)）】]+", re.IGNORECASE)
    DEFAULT_UA = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    )
    MOBILE_UA = (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1"
    )

    PLATFORM_DISPLAY_NAMES = {
        "netease_music": "网易云音乐",
        "qq_music": "QQ音乐",
        "apple_music": "Apple Music",
        "spotify": "Spotify",
        "kuwo_music": "酷我音乐",
        "kugou_music": "酷狗音乐",
    }

    def __init__(
        self,
        *,
        cookies: dict[str, str] | None = None,
        proxies: dict[str, str] | None = None,
    ):
        self.cookies = cookies or {}
        self.proxies = proxies or {}

    @classmethod
    def _clean_url(cls, raw: str) -> str:
        return raw.rstrip(".,;:!?，。；：！？》」』\"'")

    @classmethod
    def extract_music_card_urls(cls, event: Any) -> list[str]:
        """补充提取 QQ 音乐/网易云等 QQ JSON 卡片中的链接（multi_parser 默认不读取 meta.music）。"""
        urls: list[str] = []
        raw_jsons: list[Any] = []

        msg_obj = getattr(event, "message_obj", None)
        if msg_obj is not None:
            for seg in getattr(msg_obj, "message", None) or []:
                if seg.__class__.__name__ == "Json" and getattr(seg, "data", None):
                    raw_jsons.append(seg.data)
            raw_msg = getattr(msg_obj, "raw_message", None)
            if isinstance(raw_msg, dict):
                for seg in raw_msg.get("message") or []:
                    if isinstance(seg, dict) and seg.get("type") == "json":
                        data = (seg.get("data") or {}).get("data")
                        if data:
                            raw_jsons.append(data)

        for raw_data in raw_jsons:
            try:
                payload = json.loads(raw_data) if isinstance(raw_data, str) else raw_data
            except Exception:
                continue
            if not isinstance(payload, dict):
                continue
            meta = payload.get("meta")
            if not isinstance(meta, dict):
                continue
            music = meta.get("music")
            if isinstance(music, dict):
                for k in ("jumpUrl", "musicUrl", "preview"):
                    val = str(music.get(k) or "").strip()
                    if val.startswith(("http://", "https://")) and k != "preview":
                        urls.append(val)
            for box_key in ("news", "detail_1", "miniapp"):
                box = meta.get(box_key)
                if isinstance(box, dict):
                    for k in ("jumpUrl", "qqdocurl", "pcJumpUrl", "legacyUrl"):
                        val = str(box.get(k) or "").strip()
                        if val.startswith(("http://", "https://")):
                            urls.append(val)

        dedup: list[str] = []
        seen: set[str] = set()
        for u in urls:
            if u not in seen:
                seen.add(u)
                dedup.append(u)
        return dedup

    @classmethod
    def classify_url(cls, url: str) -> tuple[str, str] | None:
        """识别 URL 对应的音乐平台与粗略类型，返回 (platform_key, canonical_url)。"""
        cleaned = cls._clean_url(url)
        try:
            parsed = urlsplit(cleaned)
        except ValueError:
            return None
        host = (parsed.hostname or "").lower()
        path = (parsed.path or "").lower()
        frag = (parsed.fragment or "").lower()
        if not host:
            return None

        # 网易云音乐
        if (
            host in {"163cn.tv", "163cn.link"}
            or host == "music.163.com"
            or host.endswith(".music.163.com")
        ):
            combined = f"{path}#{frag}"
            if (
                host in {"163cn.tv", "163cn.link"}
                or any(
                    k in combined
                    for k in ("/song", "/playlist", "/album", "/program", "/dj", "id=")
                )
                or "id=" in (parsed.query or "").lower()
            ):
                return ("netease_music", cleaned)

        # QQ 音乐
        if host == "y.qq.com" or host.endswith(".y.qq.com"):
            return ("qq_music", cleaned)

        # Apple Music
        if host == "music.apple.com" or host.endswith(".music.apple.com"):
            if any(seg in path for seg in ("/song/", "/album/", "/playlist/")):
                return ("apple_music", cleaned)

        # Spotify
        if host in {"open.spotify.com", "spotify.link", "spotify.app.link"}:
            if host != "open.spotify.com" or any(
                seg in path for seg in ("/track/", "/album/", "/playlist/", "/episode/")
            ):
                return ("spotify", cleaned)

        # 酷我音乐
        if host == "kuwo.cn" or host.endswith(".kuwo.cn"):
            if any(
                seg in path
                for seg in ("/play_detail/", "/yinyue/", "/song/", "/newh5/")
            ) or "mid=" in (parsed.query or "").lower():
                return ("kuwo_music", cleaned)

        # 酷狗音乐
        if host == "kugou.com" or host.endswith(".kugou.com"):
            if (
                host.startswith(("t1.", "t2.", "t3.", "t4."))
                or any(seg in path for seg in ("/song", "/mixsong/", "/share/"))
                or "hash=" in (parsed.query or "").lower()
            ):
                return ("kugou_music", cleaned)

        return None

    @classmethod
    def find_url(
        cls,
        text: str,
        *,
        enabled_platforms: set[str] | None = None,
    ) -> tuple[str, str] | None:
        """从文本中提取首个命中的音乐链接，返回 (platform_key, url)。"""
        if not text:
            return None
        for match in cls.URL_PATTERN.finditer(text):
            hit = cls.classify_url(match.group(0))
            if not hit:
                continue
            pkey, url = hit
            if enabled_platforms is not None and pkey not in enabled_platforms:
                continue
            return (pkey, url)
        return None

    @staticmethod
    def _clean_lrc(raw_lrc: str) -> str:
        if not raw_lrc:
            return ""
        text = html.unescape(raw_lrc)
        # 去除时间标签与 LRC 元信息标签
        text = re.sub(r"\[(?:ti|ar|al|by|offset):[^\]]*\]", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\[\d{1,3}:\d{2}(?:\.\d{1,3})?\]", "", text)
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        return "\n".join(lines).strip()

    @staticmethod
    def _format_duration(seconds: int | float | None) -> str:
        if not seconds or seconds <= 0:
            return ""
        total = int(round(seconds))
        mins, secs = divmod(total, 60)
        return f"{mins:02d}:{secs:02d}"

    async def _resolve_redirects(
        self,
        session: aiohttp.ClientSession,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        proxy: str | None = None,
    ) -> tuple[str, str]:
        req_headers = {"User-Agent": self.MOBILE_UA}
        if headers:
            req_headers.update(headers)
        async with session.get(
            url, headers=req_headers, allow_redirects=True, proxy=proxy
        ) as resp:
            final_url = str(resp.url)
            body = ""
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if "text" in ctype or "html" in ctype or "json" in ctype:
                try:
                    body = await resp.text(errors="ignore")
                except Exception:
                    body = ""
            return final_url, body

    async def _fetch_lrclib_lyrics(
        self,
        session: aiohttp.ClientSession,
        *,
        track_name: str,
        artist_name: str = "",
        proxy: str | None = None,
    ) -> str:
        """通用歌词兜底（LRCLIB 公共接口，适用于 Apple Music / Spotify 等）。"""
        if not track_name:
            return ""
        params = {"track_name": track_name}
        if artist_name:
            params["artist_name"] = artist_name
        try:
            async with session.get(
                "https://lrclib.net/api/get",
                params=params,
                headers={"User-Agent": "AstrBot-LinkContextParser/1.0"},
                proxy=proxy,
                timeout=aiohttp.ClientTimeout(total=8),
            ) as resp:
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    if isinstance(data, dict):
                        plain = str(data.get("plainLyrics") or "").strip()
                        if plain:
                            return plain
                        synced = str(data.get("syncedLyrics") or "").strip()
                        if synced:
                            return self._clean_lrc(synced)
        except Exception:
            pass
        # 若精确查询未命中，再尝试 search 端点
        try:
            q = f"{track_name} {artist_name}".strip()
            async with session.get(
                "https://lrclib.net/api/search",
                params={"q": q},
                headers={"User-Agent": "AstrBot-LinkContextParser/1.0"},
                proxy=proxy,
                timeout=aiohttp.ClientTimeout(total=8),
            ) as resp:
                if resp.status == 200:
                    items = await resp.json(content_type=None)
                    if isinstance(items, list) and items:
                        first = items[0]
                        if isinstance(first, dict):
                            plain = str(first.get("plainLyrics") or "").strip()
                            if plain:
                                return plain
                            synced = str(first.get("syncedLyrics") or "").strip()
                            if synced:
                                return self._clean_lrc(synced)
        except Exception:
            pass
        return ""

    async def parse(
        self,
        platform: str,
        url: str,
        *,
        timeout: float = 25.0,
    ) -> MusicParseResult:
        display_name = self.PLATFORM_DISPLAY_NAMES.get(platform, platform)
        proxy = (self.proxies.get(platform) or "").strip() or None
        cookie = (self.cookies.get(platform) or "").strip()

        client_timeout = aiohttp.ClientTimeout(total=max(8.0, float(timeout)))
        try:
            async with aiohttp.ClientSession(timeout=client_timeout) as session:
                if platform == "netease_music":
                    return await self._parse_netease(session, url, cookie=cookie, proxy=proxy)
                if platform == "qq_music":
                    return await self._parse_qq_music(session, url, cookie=cookie, proxy=proxy)
                if platform == "apple_music":
                    return await self._parse_apple_music(session, url, proxy=proxy)
                if platform == "spotify":
                    return await self._parse_spotify(session, url, proxy=proxy)
                if platform == "kuwo_music":
                    return await self._parse_kuwo(session, url, proxy=proxy)
                if platform == "kugou_music":
                    return await self._parse_kugou(session, url, proxy=proxy)
                return MusicParseResult(
                    platform=platform,
                    display_name=display_name,
                    source_url=url,
                    error=f"暂不支持的音乐平台: {platform}",
                )
        except TimeoutError:
            return MusicParseResult(
                platform=platform,
                display_name=display_name,
                source_url=url,
                error=f"{display_name}请求超时",
            )
        except Exception as exc:
            logger.debug(f"[链接前置解析] 音乐解析异常 ({platform}): {type(exc).__name__}: {exc}")
            return MusicParseResult(
                platform=platform,
                display_name=display_name,
                source_url=url,
                error=f"{display_name}解析失败: {exc}",
            )

    # ==================== 网易云音乐 ====================
    @staticmethod
    def _extract_netease_target(url: str) -> tuple[str, str]:
        """从网易云 URL（含 #/ 哈希路由与 query）中提取 (kind, id)。"""
        parsed = urlsplit(url)
        path_and_frag = f"{parsed.path or ''}#{parsed.fragment or ''}"
        query_map: dict[str, list[str]] = {}
        if parsed.query:
            query_map.update(parse_qs(parsed.query))
        if "?" in (parsed.fragment or ""):
            frag_q = parsed.fragment.split("?", 1)[1]
            for k, v in parse_qs(frag_q).items():
                query_map.setdefault(k, v)

        item_id = (query_map.get("id") or [""])[0]
        if not item_id.isdigit():
            m = re.search(
                r"/(?:song|playlist|album|program|dj|voice)/(?:[^/?#]*?/)?(\d+)",
                path_and_frag,
                re.IGNORECASE,
            )
            if m:
                item_id = m.group(1)

        lower_pf = path_and_frag.lower()
        if "/playlist" in lower_pf:
            return ("playlist", item_id)
        if "/album" in lower_pf:
            return ("album", item_id)
        if "/program" in lower_pf or "/dj" in lower_pf or "/voice" in lower_pf:
            return ("dj_program", item_id)
        return ("song", item_id)

    async def _parse_netease(
        self,
        session: aiohttp.ClientSession,
        url: str,
        *,
        cookie: str = "",
        proxy: str | None = None,
    ) -> MusicParseResult:
        resolved_url = url
        parsed = urlsplit(url)
        if (parsed.hostname or "").lower() in {"163cn.tv", "163cn.link"}:
            resolved_url, _ = await self._resolve_redirects(session, url, proxy=proxy)

        kind, item_id = self._extract_netease_target(resolved_url)
        if not item_id:
            # 兜底请求一次落地页，防止中间跳转页
            resolved_url, page_html = await self._resolve_redirects(
                session, resolved_url, proxy=proxy
            )
            kind, item_id = self._extract_netease_target(resolved_url)
            if not item_id and page_html:
                m = re.search(r"/(song|playlist|album|program)\?id=(\d+)", page_html)
                if m:
                    kind = "dj_program" if m.group(1) == "program" else m.group(1)
                    item_id = m.group(2)

        if not item_id:
            return MusicParseResult(
                platform="netease_music",
                display_name="网易云音乐",
                source_url=resolved_url,
                error="未从网易云链接中识别到有效的歌曲/歌单/专辑 ID",
            )

        headers = {
            "User-Agent": self.DEFAULT_UA,
            "Referer": "https://music.163.com/",
        }
        if cookie:
            headers["Cookie"] = cookie

        if kind == "playlist":
            return await self._fetch_netease_playlist(
                session, item_id, resolved_url, headers=headers, proxy=proxy
            )
        if kind == "album":
            return await self._fetch_netease_album(
                session, item_id, resolved_url, headers=headers, proxy=proxy
            )
        if kind == "dj_program":
            return await self._fetch_netease_program(
                session, item_id, resolved_url, headers=headers, proxy=proxy
            )
        return await self._fetch_netease_song(
            session, item_id, resolved_url, headers=headers, proxy=proxy
        )

    async def _fetch_netease_song(
        self,
        session: aiohttp.ClientSession,
        song_id: str,
        source_url: str,
        *,
        headers: dict[str, str],
        proxy: str | None = None,
    ) -> MusicParseResult:
        detail_url = f"https://music.163.com/api/song/detail/?id={song_id}&ids=[{song_id}]"
        lyric_url = f"https://music.163.com/api/song/lyric?id={song_id}&lv=1&kv=1&tv=-1"
        comment_url = f"https://music.163.com/api/v1/resource/comments/R_SO_4_{song_id}?limit=3&offset=0"

        async def _get_json(u: str) -> dict[str, Any]:
            try:
                async with session.get(u, headers=headers, proxy=proxy) as resp:
                    if resp.status == 200:
                        return json.loads(await resp.text(errors="ignore"))
            except Exception:
                pass
            return {}

        detail_data, lyric_data, comment_data = await asyncio.gather(
            _get_json(detail_url),
            _get_json(lyric_url),
            _get_json(comment_url),
        )

        songs = detail_data.get("songs") or []
        if not songs:
            return MusicParseResult(
                platform="netease_music",
                display_name="网易云音乐",
                parse_type="song",
                source_url=source_url,
                error="未能获取到该网易云歌曲详情（可能已下架或需要登录 Cookie）",
            )

        song = songs[0]
        title = str(song.get("name") or "").strip()
        aliases = [str(a).strip() for a in (song.get("alias") or []) if a]
        if aliases:
            title_full = f"{title}（{aliases[0]}）"
        else:
            title_full = title
        artists = " / ".join(
            str(ar.get("name") or "").strip()
            for ar in (song.get("artists") or [])
            if ar.get("name")
        )
        album_obj = song.get("album") or {}
        album_name = str(album_obj.get("name") or "").strip()
        cover_url = str(album_obj.get("picUrl") or "").strip()
        duration_ms = song.get("duration") or 0
        dur_str = self._format_duration(duration_ms / 1000.0 if duration_ms else 0)

        lines: list[str] = ["类型: 单曲"]
        if album_name:
            lines.append(f"专辑: {album_name}")
        if dur_str:
            lines.append(f"时长: {dur_str}")

        raw_lrc = str((lyric_data.get("lrc") or {}).get("lyric") or "")
        raw_tlrc = str((lyric_data.get("tlyric") or {}).get("lyric") or "")
        clean_lrc = self._clean_lrc(raw_lrc)
        clean_tlrc = self._clean_lrc(raw_tlrc)
        if clean_lrc:
            lines.append(f"歌词:\n{clean_lrc}")
            if clean_tlrc and clean_tlrc != clean_lrc:
                lines.append(f"歌词翻译:\n{clean_tlrc}")
        else:
            lines.append("歌词: （纯音乐或暂无歌词）")

        hot_comments = (comment_data.get("hotComments") or [])[:3]
        if hot_comments:
            c_lines = []
            for hc in hot_comments:
                user_nick = str((hc.get("user") or {}).get("nickname") or "网友").strip()
                content = str(hc.get("content") or "").replace("\n", " ").strip()
                likes = hc.get("likedCount") or 0
                if content:
                    c_lines.append(f"- {user_nick}（{likes}赞）：{content[:140]}")
            if c_lines:
                lines.append("热评精选:\n" + "\n".join(c_lines))

        return MusicParseResult(
            platform="netease_music",
            display_name="网易云音乐",
            parse_type="song",
            title=title_full,
            author=artists,
            album=album_name,
            text="\n".join(lines),
            images=[cover_url] if cover_url else [],
            source_url=source_url,
        )

    async def _fetch_netease_playlist(
        self,
        session: aiohttp.ClientSession,
        playlist_id: str,
        source_url: str,
        *,
        headers: dict[str, str],
        proxy: str | None = None,
    ) -> MusicParseResult:
        url = f"https://music.163.com/api/v6/playlist/detail?id={playlist_id}&n=25"
        async with session.get(url, headers=headers, proxy=proxy) as resp:
            data = json.loads(await resp.text(errors="ignore"))
        pl = data.get("playlist") or {}
        if not pl:
            return MusicParseResult(
                platform="netease_music",
                display_name="网易云音乐",
                parse_type="playlist",
                source_url=source_url,
                error="未能获取到该网易云歌单详情（可能为私密歌单）",
            )
        title = str(pl.get("name") or "").strip()
        creator = str((pl.get("creator") or {}).get("nickname") or "").strip()
        desc = str(pl.get("description") or "").strip()
        tags = [str(t).strip() for t in (pl.get("tags") or []) if t]
        track_count = pl.get("trackCount") or len(pl.get("tracks") or [])
        cover = str(pl.get("coverImgUrl") or "").strip()

        lines: list[str] = [f"类型: 歌单（共 {track_count} 首）"]
        if tags:
            lines.append("标签: " + " / ".join(tags))
        if desc:
            lines.append(f"简介: {desc[:500]}")

        tracks = (pl.get("tracks") or [])[:20]
        if tracks:
            t_lines = []
            for idx, tr in enumerate(tracks, 1):
                t_name = str(tr.get("name") or "").strip()
                t_artists = "/".join(
                    str(a.get("name") or "").strip()
                    for a in (tr.get("ar") or tr.get("artists") or [])
                    if a.get("name")
                )
                t_lines.append(f"{idx}. {t_name} - {t_artists}" if t_artists else f"{idx}. {t_name}")
            if track_count and track_count > len(tracks):
                t_lines.append(f"……等共 {track_count} 首歌曲")
            lines.append("歌单曲目:\n" + "\n".join(t_lines))

        return MusicParseResult(
            platform="netease_music",
            display_name="网易云音乐",
            parse_type="playlist",
            title=title,
            author=creator,
            text="\n".join(lines),
            images=[cover] if cover else [],
            source_url=source_url,
        )

    async def _fetch_netease_album(
        self,
        session: aiohttp.ClientSession,
        album_id: str,
        source_url: str,
        *,
        headers: dict[str, str],
        proxy: str | None = None,
    ) -> MusicParseResult:
        url = f"https://music.163.com/api/album/{album_id}"
        async with session.get(url, headers=headers, proxy=proxy) as resp:
            data = json.loads(await resp.text(errors="ignore"))
        alb = data.get("album") or {}
        if not alb:
            return MusicParseResult(
                platform="netease_music",
                display_name="网易云音乐",
                parse_type="album",
                source_url=source_url,
                error="未能获取到该网易云专辑信息",
            )
        title = str(alb.get("name") or "").strip()
        artists = " / ".join(
            str(a.get("name") or "").strip()
            for a in (alb.get("artists") or [])
            if a.get("name")
        )
        desc = str(alb.get("description") or "").strip()
        company = str(alb.get("company") or "").strip()
        cover = str(alb.get("picUrl") or "").strip()
        songs = alb.get("songs") or data.get("songs") or []

        lines: list[str] = [f"类型: 专辑（共 {len(songs)} 首）"]
        if company:
            lines.append(f"发行方: {company}")
        if desc:
            lines.append(f"简介: {desc[:500]}")
        if songs:
            s_lines = []
            for idx, s in enumerate(songs[:20], 1):
                s_name = str(s.get("name") or "").strip()
                s_lines.append(f"{idx}. {s_name}")
            if len(songs) > 20:
                s_lines.append(f"……等共 {len(songs)} 首")
            lines.append("曲目列表:\n" + "\n".join(s_lines))

        return MusicParseResult(
            platform="netease_music",
            display_name="网易云音乐",
            parse_type="album",
            title=title,
            author=artists,
            album=title,
            text="\n".join(lines),
            images=[cover] if cover else [],
            source_url=source_url,
        )

    async def _fetch_netease_program(
        self,
        session: aiohttp.ClientSession,
        program_id: str,
        source_url: str,
        *,
        headers: dict[str, str],
        proxy: str | None = None,
    ) -> MusicParseResult:
        url = f"https://music.163.com/api/dj/program/detail?id={program_id}"
        async with session.get(url, headers=headers, proxy=proxy) as resp:
            data = json.loads(await resp.text(errors="ignore"))
        prog = data.get("program") or {}
        if not prog:
            return MusicParseResult(
                platform="netease_music",
                display_name="网易云音乐",
                parse_type="dj_program",
                source_url=source_url,
                error="未能获取到该网易云播客/电台节目信息",
            )
        title = str(prog.get("name") or "").strip()
        dj_name = str((prog.get("dj") or {}).get("nickname") or "").strip()
        radio_name = str((prog.get("radio") or {}).get("name") or "").strip()
        desc = str(prog.get("description") or "").strip()
        cover = str(prog.get("coverUrl") or "").strip()
        dur_str = self._format_duration((prog.get("duration") or 0) / 1000.0)

        lines: list[str] = ["类型: 播客 / 电台节目"]
        if radio_name:
            lines.append(f"所属电台: {radio_name}")
        if dur_str:
            lines.append(f"时长: {dur_str}")
        if desc:
            lines.append(f"节目简介:\n{desc[:1000]}")

        return MusicParseResult(
            platform="netease_music",
            display_name="网易云音乐",
            parse_type="dj_program",
            title=title,
            author=dj_name,
            text="\n".join(lines),
            images=[cover] if cover else [],
            source_url=source_url,
        )

    # ==================== QQ 音乐 ====================
    @staticmethod
    def _extract_qq_target(url: str, page_html: str = "") -> tuple[str, str]:
        """提取 QQ 音乐类型与标识：('song'|'songid'|'playlist'|'album', id)。"""
        parsed = urlsplit(url)
        query = parse_qs(parsed.query)
        path = parsed.path or ""

        # 歌单
        for key in ("id", "disstid"):
            if "/playlist" in path.lower() or "playsquare" in path.lower() or "taoge" in path.lower():
                val = (query.get(key) or [""])[0]
                if val.isdigit():
                    return ("playlist", val)
        m = re.search(r"/playlist/(\d+)", path, re.IGNORECASE)
        if m:
            return ("playlist", m.group(1))

        # 专辑
        m = re.search(r"/albumDetail/([a-zA-Z0-9]+)", path, re.IGNORECASE) or re.search(
            r"/album/([a-zA-Z0-9]+)", path, re.IGNORECASE
        )
        if m:
            return ("album", m.group(1))
        if (query.get("albummid") or [""])[0]:
            return ("album", query["albummid"][0])

        # 单曲 songmid
        for pat in (
            r"/songDetail/([a-zA-Z0-9]+)",
            r"/msong/([a-zA-Z0-9]+)",
            r"/song/([a-zA-Z0-9]+)",
        ):
            m = re.search(pat, path, re.IGNORECASE)
            if m:
                val = m.group(1)
                return ("songid" if val.isdigit() else "song", val)
        if (query.get("songmid") or [""])[0]:
            return ("song", query["songmid"][0])
        if (query.get("songid") or [""])[0] and query["songid"][0].isdigit():
            return ("songid", query["songid"][0])

        # 从落地页 HTML 回退提取
        if page_html:
            m = re.search(r'songmid["\']?\s*[:=]\s*["\']?([a-zA-Z0-9]{14})', page_html)
            if m:
                return ("song", m.group(1))
            m = re.search(r'albummid["\']?\s*[:=]\s*["\']?([a-zA-Z0-9]{14})', page_html)
            if m:
                return ("album", m.group(1))
            m = re.search(r'disstid["\']?\s*[:=]\s*["\']?(\d{6,})', page_html)
            if m:
                return ("playlist", m.group(1))

        return ("song", "")

    async def _parse_qq_music(
        self,
        session: aiohttp.ClientSession,
        url: str,
        *,
        cookie: str = "",
        proxy: str | None = None,
    ) -> MusicParseResult:
        kind, item_id = self._extract_qq_target(url)
        resolved_url = url
        if not item_id:
            resolved_url, page_html = await self._resolve_redirects(
                session, url, proxy=proxy
            )
            kind, item_id = self._extract_qq_target(resolved_url, page_html)

        if not item_id:
            return MusicParseResult(
                platform="qq_music",
                display_name="QQ音乐",
                source_url=resolved_url,
                error="未从 QQ 音乐链接中识别到有效的歌曲/歌单/专辑标识",
            )

        headers = {
            "User-Agent": self.DEFAULT_UA,
            "Referer": "https://y.qq.com/",
        }
        if cookie:
            headers["Cookie"] = cookie

        if kind == "playlist":
            return await self._fetch_qq_playlist(
                session, item_id, resolved_url, headers=headers, proxy=proxy
            )
        if kind == "album":
            return await self._fetch_qq_album(
                session, item_id, resolved_url, headers=headers, proxy=proxy
            )
        return await self._fetch_qq_song(
            session,
            item_id,
            resolved_url,
            is_numeric_id=(kind == "songid"),
            headers=headers,
            proxy=proxy,
        )

    async def _fetch_qq_song(
        self,
        session: aiohttp.ClientSession,
        ident: str,
        source_url: str,
        *,
        is_numeric_id: bool,
        headers: dict[str, str],
        proxy: str | None = None,
    ) -> MusicParseResult:
        detail_params = (
            {"songid": ident, "tmpl": "v2.0", "format": "json"}
            if is_numeric_id
            else {"songmid": ident, "tmpl": "v2.0", "format": "json"}
        )
        async with session.get(
            "https://c.y.qq.com/v8/fcg-bin/fcg_play_single_song.fcg",
            params=detail_params,
            headers=headers,
            proxy=proxy,
        ) as resp:
            data = json.loads(await resp.text(errors="ignore"))

        items = data.get("data") or []
        if not items:
            return MusicParseResult(
                platform="qq_music",
                display_name="QQ音乐",
                parse_type="song",
                source_url=source_url,
                error="未能获取到该 QQ 音乐歌曲信息",
            )

        song = items[0]
        songmid = str(song.get("mid") or ("" if is_numeric_id else ident)).strip()
        title = str(song.get("title") or song.get("name") or "").strip()
        subtitle = str(song.get("subtitle") or "").strip()
        if subtitle and subtitle not in title:
            title = f"{title}（{subtitle}）"
        artists = " / ".join(
            str(s.get("name") or "").strip()
            for s in (song.get("singer") or [])
            if s.get("name")
        )
        album_obj = song.get("album") or {}
        album_name = str(album_obj.get("title") or album_obj.get("name") or "").strip()
        albummid = str(album_obj.get("mid") or "").strip()
        cover_url = (
            f"https://y.gtimg.cn/music/photo_new/T002R500x500M000{albummid}.jpg"
            if albummid
            else ""
        )
        dur_str = self._format_duration(song.get("interval"))
        pub_time = str(song.get("time_public") or album_obj.get("time_public") or "").strip()

        # 获取歌词
        clean_lrc = ""
        clean_trans = ""
        if songmid:
            try:
                async with session.get(
                    "https://c.y.qq.com/lyric/fcgi-bin/fcg_query_lyric_new.fcg",
                    params={"songmid": songmid, "format": "json", "nobase64": "1"},
                    headers=headers,
                    proxy=proxy,
                ) as lresp:
                    if lresp.status == 200:
                        ldata = json.loads(await lresp.text(errors="ignore"))
                        raw_l = str(ldata.get("lyric") or "")
                        raw_t = str(ldata.get("trans") or "")
                        # 兼容部分接口返回 base64
                        if raw_l and "[" not in raw_l and len(raw_l) > 20:
                            try:
                                raw_l = base64.b64decode(raw_l).decode("utf-8", errors="ignore")
                            except Exception:
                                pass
                        if raw_t and "[" not in raw_t and len(raw_t) > 20:
                            try:
                                raw_t = base64.b64decode(raw_t).decode("utf-8", errors="ignore")
                            except Exception:
                                pass
                        clean_lrc = self._clean_lrc(raw_l)
                        clean_trans = self._clean_lrc(raw_t)
            except Exception:
                pass

        lines: list[str] = ["类型: 单曲"]
        if album_name:
            lines.append(f"专辑: {album_name}")
        if pub_time:
            lines.append(f"发行日期: {pub_time}")
        if dur_str:
            lines.append(f"时长: {dur_str}")
        if clean_lrc:
            lines.append(f"歌词:\n{clean_lrc}")
            if clean_trans and clean_trans != clean_lrc:
                lines.append(f"歌词翻译:\n{clean_trans}")
        else:
            lines.append("歌词: （纯音乐或暂无歌词）")

        return MusicParseResult(
            platform="qq_music",
            display_name="QQ音乐",
            parse_type="song",
            title=title,
            author=artists,
            album=album_name,
            text="\n".join(lines),
            images=[cover_url] if cover_url else [],
            source_url=source_url,
        )

    async def _fetch_qq_playlist(
        self,
        session: aiohttp.ClientSession,
        disstid: str,
        source_url: str,
        *,
        headers: dict[str, str],
        proxy: str | None = None,
    ) -> MusicParseResult:
        params = {
            "type": "1",
            "json": "1",
            "utf8": "1",
            "onlysong": "0",
            "disstid": disstid,
            "format": "json",
        }
        async with session.get(
            "https://c.y.qq.com/qzone/fcg-bin/fcg_ucc_getcdinfo_byids_cp.fcg",
            params=params,
            headers=headers,
            proxy=proxy,
        ) as resp:
            data = json.loads(await resp.text(errors="ignore"))

        cdlist = data.get("cdlist") or []
        if not cdlist:
            return MusicParseResult(
                platform="qq_music",
                display_name="QQ音乐",
                parse_type="playlist",
                source_url=source_url,
                error="未能获取到该 QQ 音乐歌单信息",
            )
        cd = cdlist[0]
        title = html.unescape(str(cd.get("dissname") or "").strip())
        creator = html.unescape(str(cd.get("nickname") or cd.get("nick") or "").strip())
        desc = html.unescape(str(cd.get("desc") or "").strip())
        tags = [str(t.get("name") or "").strip() for t in (cd.get("tags") or []) if t.get("name")]
        total = cd.get("total_song_num") or cd.get("songnum") or len(cd.get("songlist") or [])
        cover = str(cd.get("logo") or "").strip()

        lines: list[str] = [f"类型: 歌单（共 {total} 首）"]
        if tags:
            lines.append("标签: " + " / ".join(tags))
        if desc:
            lines.append(f"简介: {desc[:500]}")
        songs = (cd.get("songlist") or [])[:20]
        if songs:
            s_lines = []
            for idx, s in enumerate(songs, 1):
                s_name = html.unescape(str(s.get("songname") or "").strip())
                s_artist = "/".join(
                    str(a.get("name") or "").strip()
                    for a in (s.get("singer") or [])
                    if a.get("name")
                )
                s_lines.append(f"{idx}. {s_name} - {s_artist}" if s_artist else f"{idx}. {s_name}")
            if total and total > len(songs):
                s_lines.append(f"……等共 {total} 首歌曲")
            lines.append("歌单曲目:\n" + "\n".join(s_lines))

        return MusicParseResult(
            platform="qq_music",
            display_name="QQ音乐",
            parse_type="playlist",
            title=title,
            author=creator,
            text="\n".join(lines),
            images=[cover] if cover else [],
            source_url=source_url,
        )

    async def _fetch_qq_album(
        self,
        session: aiohttp.ClientSession,
        albummid: str,
        source_url: str,
        *,
        headers: dict[str, str],
        proxy: str | None = None,
    ) -> MusicParseResult:
        async with session.get(
            "https://c.y.qq.com/v8/fcg-bin/fcg_v8_album_info_cp.fcg",
            params={"albummid": albummid, "format": "json"},
            headers=headers,
            proxy=proxy,
        ) as resp:
            data = json.loads(await resp.text(errors="ignore"))
        alb = data.get("data") or {}
        if not alb:
            return MusicParseResult(
                platform="qq_music",
                display_name="QQ音乐",
                parse_type="album",
                source_url=source_url,
                error="未能获取到该 QQ 音乐专辑信息",
            )
        title = html.unescape(str(alb.get("name") or "").strip())
        author = html.unescape(str(alb.get("singername") or "").strip())
        desc = html.unescape(str(alb.get("desc") or "").strip())
        a_date = str(alb.get("aDate") or "").strip()
        genre = str(alb.get("genre") or "").strip()
        cover = f"https://y.gtimg.cn/music/photo_new/T002R500x500M000{albummid}.jpg"
        songs = alb.get("list") or []

        lines: list[str] = [f"类型: 专辑（共 {len(songs)} 首）"]
        if a_date:
            lines.append(f"发行日期: {a_date}")
        if genre:
            lines.append(f"流派: {genre}")
        if desc:
            lines.append(f"简介: {desc[:500]}")
        if songs:
            s_lines = [
                f"{idx}. {html.unescape(str(s.get('songname') or '').strip())}"
                for idx, s in enumerate(songs[:20], 1)
            ]
            if len(songs) > 20:
                s_lines.append(f"……等共 {len(songs)} 首")
            lines.append("曲目列表:\n" + "\n".join(s_lines))

        return MusicParseResult(
            platform="qq_music",
            display_name="QQ音乐",
            parse_type="album",
            title=title,
            author=author,
            album=title,
            text="\n".join(lines),
            images=[cover],
            source_url=source_url,
        )

    # ==================== Apple Music ====================
    async def _parse_apple_music(
        self,
        session: aiohttp.ClientSession,
        url: str,
        *,
        proxy: str | None = None,
    ) -> MusicParseResult:
        parsed = urlsplit(url)
        parts = [p for p in (parsed.path or "").split("/") if p]
        country = "cn"
        if parts and len(parts[0]) == 2 and parts[0].isalpha():
            country = parts[0].lower()
        query = parse_qs(parsed.query)
        track_id = (query.get("i") or [""])[0]
        item_id = ""
        is_album = "/album/" in (parsed.path or "").lower()
        for seg in reversed(parts):
            if seg.isdigit():
                item_id = seg
                break

        lookup_id = track_id if track_id.isdigit() else item_id
        if not lookup_id:
            return MusicParseResult(
                platform="apple_music",
                display_name="Apple Music",
                source_url=url,
                error="未从 Apple Music 链接中识别到有效的曲目或专辑 ID",
            )

        params = {"id": lookup_id, "country": country}
        if is_album and not track_id:
            params["entity"] = "song"

        async with session.get(
            "https://itunes.apple.com/lookup",
            params=params,
            headers={"User-Agent": self.DEFAULT_UA},
            proxy=proxy,
        ) as resp:
            data = json.loads(await resp.text(errors="ignore"))

        results = data.get("results") or []
        if not results:
            # 换美区再试一次，避免区域版权差异
            params["country"] = "us"
            async with session.get(
                "https://itunes.apple.com/lookup",
                params=params,
                headers={"User-Agent": self.DEFAULT_UA},
                proxy=proxy,
            ) as resp2:
                data = json.loads(await resp2.text(errors="ignore"))
            results = data.get("results") or []

        if not results:
            return MusicParseResult(
                platform="apple_music",
                display_name="Apple Music",
                source_url=url,
                error="iTunes/Apple Music 未查询到对应曲目或专辑",
            )

        primary = results[0]
        wrapper = str(primary.get("wrapperType") or "").lower()
        artwork = str(primary.get("artworkUrl100") or primary.get("artworkUrl60") or "")
        if artwork:
            artwork = re.sub(r"/\d+x\d+bb\.", "/600x600bb.", artwork)

        if wrapper == "collection" or (is_album and not track_id):
            title = str(primary.get("collectionName") or "").strip()
            author = str(primary.get("artistName") or "").strip()
            genre = str(primary.get("primaryGenreName") or "").strip()
            release = str(primary.get("releaseDate") or "")[:10]
            tracks = [r for r in results[1:] if r.get("wrapperType") == "track"]
            track_count = primary.get("trackCount") or len(tracks)

            lines = [f"类型: 专辑（共 {track_count} 首）"]
            if genre:
                lines.append(f"流派: {genre}")
            if release:
                lines.append(f"发行日期: {release}")
            if tracks:
                t_lines = [
                    f"{idx}. {str(t.get('trackName') or '').strip()}"
                    for idx, t in enumerate(tracks[:20], 1)
                ]
                if len(tracks) > 20:
                    t_lines.append(f"……等共 {len(tracks)} 首")
                lines.append("曲目列表:\n" + "\n".join(t_lines))

            return MusicParseResult(
                platform="apple_music",
                display_name="Apple Music",
                parse_type="album",
                title=title,
                author=author,
                album=title,
                text="\n".join(lines),
                images=[artwork] if artwork else [],
                source_url=url,
            )

        # 单曲
        title = str(primary.get("trackName") or primary.get("collectionName") or "").strip()
        author = str(primary.get("artistName") or "").strip()
        album = str(primary.get("collectionName") or "").strip()
        genre = str(primary.get("primaryGenreName") or "").strip()
        release = str(primary.get("releaseDate") or "")[:10]
        dur_str = self._format_duration((primary.get("trackTimeMillis") or 0) / 1000.0)
        lyrics = await self._fetch_lrclib_lyrics(
            session, track_name=title, artist_name=author, proxy=proxy
        )

        lines = ["类型: 单曲"]
        if album:
            lines.append(f"专辑: {album}")
        if genre:
            lines.append(f"流派: {genre}")
        if release:
            lines.append(f"发行日期: {release}")
        if dur_str:
            lines.append(f"时长: {dur_str}")
        if lyrics:
            lines.append(f"歌词:\n{lyrics}")

        return MusicParseResult(
            platform="apple_music",
            display_name="Apple Music",
            parse_type="song",
            title=title,
            author=author,
            album=album,
            text="\n".join(lines),
            images=[artwork] if artwork else [],
            source_url=url,
        )

    # ==================== Spotify ====================
    async def _parse_spotify(
        self,
        session: aiohttp.ClientSession,
        url: str,
        *,
        proxy: str | None = None,
    ) -> MusicParseResult:
        resolved_url = url
        parsed = urlsplit(url)
        if (parsed.hostname or "").lower() in {"spotify.link", "spotify.app.link"}:
            resolved_url, _ = await self._resolve_redirects(session, url, proxy=proxy)

        m = re.search(
            r"open\.spotify\.com/(?:intl-[a-z-]+/)?(track|album|playlist|episode)/([a-zA-Z0-9]+)",
            resolved_url,
            re.IGNORECASE,
        )
        kind = m.group(1).lower() if m else "track"
        spotify_id = m.group(2) if m else ""
        canonical = (
            f"https://open.spotify.com/{kind}/{spotify_id}"
            if spotify_id
            else resolved_url
        )

        title = ""
        author = ""
        cover = ""
        try:
            async with session.get(
                "https://open.spotify.com/oembed",
                params={"url": canonical},
                headers={"User-Agent": self.DEFAULT_UA},
                proxy=proxy,
            ) as resp:
                if resp.status == 200:
                    odata = await resp.json(content_type=None)
                    if isinstance(odata, dict):
                        title = str(odata.get("title") or "").strip()
                        cover = str(odata.get("thumbnail_url") or "").strip()
        except Exception:
            pass

        # 通过 embed 页面补充歌手 / 标题
        if spotify_id:
            try:
                async with session.get(
                    f"https://open.spotify.com/embed/{kind}/{spotify_id}",
                    headers={"User-Agent": self.DEFAULT_UA},
                    proxy=proxy,
                ) as eresp:
                    if eresp.status == 200:
                        embed_html = await eresp.text(errors="ignore")
                        soup = BeautifulSoup(embed_html, "html.parser")
                        page_title = (soup.title.get_text(" ", strip=True) if soup.title else "")
                        # 例: "Never Gonna Give You Up - Rick Astley | Spotify"
                        clean_pt = re.sub(r"\s*\|\s*Spotify\s*$", "", page_title).strip()
                        if " - " in clean_pt:
                            t_part, a_part = clean_pt.rsplit(" - ", 1)
                            if not title:
                                title = t_part.strip()
                            if not author:
                                author = a_part.strip()
            except Exception:
                pass

        if not title:
            return MusicParseResult(
                platform="spotify",
                display_name="Spotify",
                source_url=canonical,
                error="未能获取到该 Spotify 链接信息",
            )

        parse_type = "song" if kind == "track" else ("playlist" if kind == "playlist" else "album")
        type_label = {"track": "单曲", "album": "专辑", "playlist": "歌单", "episode": "播客单集"}.get(
            kind, "音乐"
        )
        lines = [f"类型: {type_label}"]
        if kind == "track":
            lyrics = await self._fetch_lrclib_lyrics(
                session, track_name=title, artist_name=author, proxy=proxy
            )
            if lyrics:
                lines.append(f"歌词:\n{lyrics}")

        return MusicParseResult(
            platform="spotify",
            display_name="Spotify",
            parse_type=parse_type,
            title=title,
            author=author,
            text="\n".join(lines),
            images=[cover] if cover else [],
            source_url=canonical,
        )

    # ==================== 酷我音乐 ====================
    async def _parse_kuwo(
        self,
        session: aiohttp.ClientSession,
        url: str,
        *,
        proxy: str | None = None,
    ) -> MusicParseResult:
        m = re.search(r"(?:play_detail|yinyue|song)/(\d+)", url) or re.search(
            r"[?&](?:mid|musicId)=(\d+)", url, re.IGNORECASE
        )
        music_id = m.group(1) if m else ""
        resolved_url = url
        if not music_id:
            resolved_url, _ = await self._resolve_redirects(session, url, proxy=proxy)
            m = re.search(r"(?:play_detail|yinyue|song)/(\d+)", resolved_url) or re.search(
                r"[?&](?:mid|musicId)=(\d+)", resolved_url, re.IGNORECASE
            )
            music_id = m.group(1) if m else ""

        if not music_id:
            return MusicParseResult(
                platform="kuwo_music",
                display_name="酷我音乐",
                source_url=resolved_url,
                error="未从酷我音乐链接中识别到歌曲 ID",
            )

        async with session.get(
            "https://m.kuwo.cn/newh5/singles/songinfoandlrc",
            params={"musicId": music_id},
            headers={"User-Agent": self.MOBILE_UA, "Referer": "https://m.kuwo.cn/"},
            proxy=proxy,
        ) as resp:
            data = json.loads(await resp.text(errors="ignore"))

        inner = data.get("data") or {}
        info = inner.get("songinfo") or {}
        title = html.unescape(str(info.get("songName") or "").strip())
        if not title:
            return MusicParseResult(
                platform="kuwo_music",
                display_name="酷我音乐",
                source_url=resolved_url,
                error="未能获取到该酷我音乐歌曲信息",
            )
        author = html.unescape(str(info.get("artist") or "").strip())
        album = html.unescape(str(info.get("album") or "").strip())
        cover = str(info.get("pic") or "").strip()
        dur_str = str(info.get("songTimeMinutes") or "").strip()

        lrc_items = inner.get("lrclist") or []
        lrc_lines = [
            html.unescape(str(item.get("lineLyric") or "").strip())
            for item in lrc_items
            if isinstance(item, dict) and str(item.get("lineLyric") or "").strip()
        ]
        lines = ["类型: 单曲"]
        if album:
            lines.append(f"专辑: {album}")
        if dur_str:
            lines.append(f"时长: {dur_str}")
        if lrc_lines:
            lines.append("歌词:\n" + "\n".join(lrc_lines))

        return MusicParseResult(
            platform="kuwo_music",
            display_name="酷我音乐",
            parse_type="song",
            title=title,
            author=author,
            album=album,
            text="\n".join(lines),
            images=[cover] if cover else [],
            source_url=resolved_url,
        )

    # ==================== 酷狗音乐 ====================
    async def _parse_kugou(
        self,
        session: aiohttp.ClientSession,
        url: str,
        *,
        proxy: str | None = None,
    ) -> MusicParseResult:
        resolved_url, page_html = await self._resolve_redirects(
            session, url, proxy=proxy
        )
        parsed = urlsplit(resolved_url)
        query = parse_qs(parsed.query)
        song_hash = (query.get("hash") or [""])[0]
        if not song_hash and page_html:
            m = re.search(r'"hash"\s*:\s*"([A-Fa-f0-9]{32})"', page_html)
            if m:
                song_hash = m.group(1)

        title = ""
        author = ""
        cover = ""
        album = ""

        if song_hash:
            try:
                async with session.get(
                    "https://m.kugou.com/app/i/getSongInfo.php",
                    params={"cmd": "playInfo", "hash": song_hash},
                    headers={"User-Agent": self.MOBILE_UA},
                    proxy=proxy,
                ) as resp:
                    if resp.status == 200:
                        info = json.loads(await resp.text(errors="ignore"))
                        title = str(info.get("songName") or "").strip()
                        author = str(info.get("singerName") or info.get("author_name") or "").strip()
                        cover = str(info.get("album_img") or info.get("imgUrl") or "").replace("{size}", "400").strip()
            except Exception:
                pass

        # 兜底从分享页 HTML 的 og:title / title 提取
        if not title and page_html:
            soup = BeautifulSoup(page_html, "html.parser")
            og_title = soup.find("meta", attrs={"property": "og:title"})
            if og_title and og_title.get("content"):
                raw_t = str(og_title["content"]).strip()
                if " - " in raw_t:
                    author, title = [p.strip() for p in raw_t.split(" - ", 1)]
                else:
                    title = raw_t
            elif soup.title:
                raw_t = re.sub(r"[-_—]\s*酷狗音乐.*$", "", soup.title.get_text(" ", strip=True)).strip()
                if " - " in raw_t:
                    author, title = [p.strip() for p in raw_t.split(" - ", 1)]
                else:
                    title = raw_t
            if not cover:
                og_img = soup.find("meta", attrs={"property": "og:image"})
                if og_img and og_img.get("content"):
                    cover = str(og_img["content"]).strip()

        if not title:
            return MusicParseResult(
                platform="kugou_music",
                display_name="酷狗音乐",
                source_url=resolved_url,
                error="未能从酷狗音乐链接中提取到歌曲信息（可能受版权或页面校验限制）",
            )

        lyrics = await self._fetch_lrclib_lyrics(
            session, track_name=title, artist_name=author, proxy=proxy
        )
        lines = ["类型: 单曲"]
        if album:
            lines.append(f"专辑: {album}")
        if lyrics:
            lines.append(f"歌词:\n{lyrics}")

        return MusicParseResult(
            platform="kugou_music",
            display_name="酷狗音乐",
            parse_type="song",
            title=title,
            author=author,
            album=album,
            text="\n".join(lines),
            images=[cover] if cover else [],
            source_url=resolved_url,
        )
