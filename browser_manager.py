"""无头浏览器自动检测、查找与安装管理器（Playwright Chromium）。

职责：
1. 优先复用设备已安装的 Playwright Chromium 缓存目录或系统已安装的 Chromium / Chrome / Edge 可执行文件；
2. 当本机不存在任何可用的无头浏览器时，在开关允许的前提下自动调用 `playwright install chromium` 安装，
   并优先缓存到本插件独立数据目录，避免依赖其他插件。
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
from pathlib import Path
from typing import Any

from astrbot.api import logger
from astrbot.core.utils.astrbot_path import get_astrbot_data_path

# 跨平台常见系统 Chromium / Chrome / Edge 可执行路径
_SYSTEM_CHROMIUM_BINARIES: tuple[str, ...] = (
    "chromium",
    "chromium-browser",
    "google-chrome",
    "google-chrome-stable",
    "msedge",
    "microsoft-edge",
    "microsoft-edge-stable",
)

_SYSTEM_CHROMIUM_PATHS: tuple[str, ...] = (
    # Linux
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
    "/usr/bin/microsoft-edge",
    "/usr/bin/microsoft-edge-stable",
    "/snap/bin/chromium",
    # macOS
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    # Windows
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
)

_INSTALL_LOCK = asyncio.Lock()
_INSTALL_ATTEMPTED = False
_INSTALL_SUCCEEDED = False


def _plugin_browsers_dir() -> Path:
    return Path(get_astrbot_data_path()) / "plugin_data" / "astrbot_plugin_link_context_parser" / "browsers"


def _candidate_playwright_browser_dirs() -> list[Path]:
    """枚举设备上可能已存在的 Playwright 浏览器缓存目录（按优先级）。"""
    dirs: list[Path] = []
    env_dir = str(os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "") or "").strip()
    if env_dir and env_dir != "0":
        dirs.append(Path(env_dir))

    # 1. 本插件独立缓存目录
    dirs.append(_plugin_browsers_dir())

    # 2. Playwright 默认缓存目录（Linux / macOS / Windows）
    home = Path.home()
    dirs.append(home / ".cache" / "ms-playwright")
    dirs.append(home / "Library" / "Caches" / "ms-playwright")
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        dirs.append(Path(local_app) / "ms-playwright")
    dirs.append(Path("/root/.cache/ms-playwright"))
    dirs.append(Path("/ms-playwright"))

    # 3. 同机 AstrBot 数据目录可能已下载的 Playwright 浏览器缓存（仅只读发现，不强依赖）
    data_roots = [
        Path(get_astrbot_data_path()) / "plugin_data",
        Path(__file__).resolve().parents[2] / "plugin_data",
    ]
    for data_root in data_roots:
        if data_root.is_dir():
            try:
                for child in data_root.iterdir():
                    bdir = child / "browsers"
                    if bdir.is_dir():
                        dirs.append(bdir)
            except OSError:
                pass

    # 去重保序
    dedup: list[Path] = []
    seen: set[str] = set()
    for p in dirs:
        try:
            resolved = p.resolve()
        except OSError:
            resolved = p
        key = str(resolved)
        if key not in seen:
            seen.add(key)
            dedup.append(resolved)
    return dedup


def _find_chromium_in_pw_dir(base_dir: Path) -> str | None:
    """在指定的 Playwright browsers 目录中查找已存在的 chromium / headless_shell 可执行文件。"""
    if not base_dir.is_dir():
        return None
    patterns = (
        "chromium-*/chrome-linux/chrome",
        "chromium-*/chrome-linux64/chrome",
        "chromium_headless_shell-*/chrome-linux/headless_shell",
        "chromium_headless_shell-*/chrome-linux64/headless_shell",
        "chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell",
        "chromium_headless_shell-*/chrome-headless-shell-linux/chrome-headless-shell",
        "chromium-*/chrome-mac*/Chromium.app/Contents/MacOS/Chromium",
        "chromium-*/chrome-win*/chrome.exe",
        "chromium_headless_shell-*/chrome-win*/headless_shell.exe",
        "chromium_headless_shell-*/chrome-headless-shell-win*/chrome-headless-shell.exe",
    )
    for pattern in patterns:
        try:
            matches = sorted(base_dir.glob(pattern), reverse=True)
        except OSError:
            continue
        for candidate in matches:
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
    return None


def find_existing_browser() -> tuple[str | None, str | None]:
    """检测设备上已存在的无头浏览器。

    返回: (playwright_browsers_path, executable_path)
    - 若命中某个 Playwright 缓存目录，返回 (browsers_dir, None) 或 (browsers_dir, exe_path)
    - 若命中系统已安装的 Chrome/Chromium/Edge，返回 (None, executable_path)
    - 均未找到时返回 (None, None)
    """
    for bdir in _candidate_playwright_browser_dirs():
        exe = _find_chromium_in_pw_dir(bdir)
        if exe:
            return str(bdir), exe

    for name in _SYSTEM_CHROMIUM_BINARIES:
        found = shutil.which(name)
        if found and os.path.isfile(found):
            return None, found

    for path_str in _SYSTEM_CHROMIUM_PATHS:
        if os.path.isfile(path_str) and os.access(path_str, os.X_OK):
            return None, path_str

    return None, None


async def _ensure_playwright_package() -> bool:
    try:
        import playwright.async_api  # noqa: F401

        return True
    except Exception:
        pass

    logger.info("[链接前置解析] 未检测到 playwright Python 包，尝试自动安装...")
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "pip",
            "install",
            "--no-input",
            "playwright",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=240.0)
        if proc.returncode == 0:
            logger.info("[链接前置解析] playwright Python 包自动安装成功")
            return True
        logger.warning(
            f"[链接前置解析] playwright Python 包安装失败 (code={proc.returncode}): "
            f"{stderr.decode('utf-8', errors='replace')[:300]}"
        )
    except Exception as exc:
        logger.warning(f"[链接前置解析] 自动安装 playwright 异常: {type(exc).__name__}: {exc}")
    return False


async def ensure_headless_browser(
    *,
    auto_install: bool = True,
) -> tuple[bool, dict[str, Any]]:
    """确保当前环境可启动 Playwright Chromium 无头浏览器。

    返回: (ready, launch_kwargs)
    - 自动检测已有 Playwright Chromium 或系统 Chrome/Chromium/Edge；
    - 找不到且 auto_install=True 时自动安装 Playwright Chromium 到插件缓存目录；
    - 返回可直接传给 `p.chromium.launch(**launch_kwargs)` 的参数字典。
    """
    global _INSTALL_ATTEMPTED, _INSTALL_SUCCEEDED

    base_args = [
        "--no-sandbox",
        "--disable-setuid-sandbox",
        "--disable-dev-shm-usage",
        "--disable-blink-features=AutomationControlled",
    ]
    launch_kwargs: dict[str, Any] = {"headless": True, "args": base_args}

    if not await _ensure_playwright_package():
        return False, launch_kwargs

    # 1. 先检测是否已有可用的浏览器（Playwright 缓存或系统浏览器）
    pw_dir, exe_path = find_existing_browser()
    if pw_dir:
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = pw_dir
        if exe_path:
            launch_kwargs["executable_path"] = exe_path
        return True, launch_kwargs
    if exe_path:
        launch_kwargs["executable_path"] = exe_path
        return True, launch_kwargs

    if not auto_install:
        return False, launch_kwargs

    # 2. 本机未找到任何浏览器：加锁执行一次自动安装
    async with _INSTALL_LOCK:
        # 二次检查，防止并发重复安装
        pw_dir, exe_path = find_existing_browser()
        if pw_dir:
            os.environ["PLAYWRIGHT_BROWSERS_PATH"] = pw_dir
            if exe_path:
                launch_kwargs["executable_path"] = exe_path
            return True, launch_kwargs
        if exe_path:
            launch_kwargs["executable_path"] = exe_path
            return True, launch_kwargs

        if _INSTALL_ATTEMPTED and not _INSTALL_SUCCEEDED:
            return False, launch_kwargs

        _INSTALL_ATTEMPTED = True
        target_dir = _plugin_browsers_dir()
        target_dir.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ)
        env["PLAYWRIGHT_BROWSERS_PATH"] = str(target_dir)

        logger.info(
            f"[链接前置解析] 未检测到可用的无头浏览器，正在自动安装 Chromium 至 {target_dir} ..."
        )
        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "playwright",
                "install",
                "chromium",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=600.0)
            if proc.returncode == 0:
                os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(target_dir)
                _INSTALL_SUCCEEDED = True
                installed_exe = _find_chromium_in_pw_dir(target_dir)
                if installed_exe:
                    launch_kwargs["executable_path"] = installed_exe
                logger.info("[链接前置解析] Playwright Chromium 自动安装完成，已就绪")
                return True, launch_kwargs
            logger.warning(
                f"[链接前置解析] Playwright Chromium 自动安装失败 (code={proc.returncode}): "
                f"{stderr.decode('utf-8', errors='replace')[:400]}"
            )
        except Exception as exc:
            logger.warning(
                f"[链接前置解析] 自动安装 Playwright Chromium 异常: {type(exc).__name__}: {exc}"
            )
        return False, launch_kwargs
