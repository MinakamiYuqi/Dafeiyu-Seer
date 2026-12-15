# -*- coding: utf-8 -*-
"""Unified rendering core for all 7 seer_expert card renderers.

Replaces 7 duplicated Playwright cold-launch blocks, 5 duplicated CDN URL maps,
5 sequential HTTP portrait download loops, and 6 `autoescape=False` Jinja2 setups:
  - Lazy singleton Playwright Chromium browser (loop-aware, auto-recovers on crash)
  - Bounded concurrent asset fetching (`Semaphore(12)`) with deduplication + local icon cache
  - `jinja2.Environment(..., autoescape=True)` everywhere (prevents HTML/XSS injection)
  - Clean `close_browser()` hook for plugin `terminate()`
"""
from __future__ import annotations

import asyncio
import base64
import io
import logging
import os
import sys
import time
import types
from typing import Any, Iterable

import aiohttp

logger = logging.getLogger(__name__)

# Single source of truth for CDN asset URLs
ASSET_URLS: dict[str, list[str]] = {
    "body": [
        "https://newseer.61.com/web/monster/body/{}.png",
        "https://cnb.cool/SeerAPI/seer-unity-assets/-/git/raw/main/newseer/assets/art/ui/assets/pet/body/{}.png",
        "https://raw.githubusercontent.com/SeerAPI/seer-unity-assets/refs/heads/main/newseer/assets/art/ui/assets/pet/body/{}.png",
    ],
    "head": [
        "https://newseer.61.com/web/monster/head/{}.png",
        "https://cnb.cool/SeerAPI/seer-unity-assets/-/git/raw/main/newseer/assets/art/ui/assets/pet/head/{}.png",
    ],
    "mint": [
        "https://newseer.61.com/web/countermark/icon/{}.png",
        "https://cnb.cool/SeerAPI/seer-unity-assets/-/git/raw/main/newseer/assets/art/ui/assets/countermark/icon/{}.png",
    ],
    "gem": [
        "https://raw.githubusercontent.com/SeerAPI/seer-unity-assets/main/newseer/assets/art/ui/assets/countermark/gem/{}.png",
    ],
    "suit": [
        "https://cnb.cool/SeerAPI/seer-unity-assets/-/git/raw/main/newseer/assets/art/ui/assets/item/cloth/suiticon/{}.png",
        "https://raw.githubusercontent.com/SeerAPI/seer-unity-assets/refs/heads/main/newseer/assets/art/ui/assets/item/cloth/suiticon/{}.png",
    ],
    "eye": [
        "https://cnb.cool/SeerAPI/seer-unity-assets/-/git/raw/main/newseer/assets/art/ui/assets/item/cloth/prev/{}.png",
        "https://raw.githubusercontent.com/SeerAPI/seer-unity-assets/refs/heads/main/newseer/assets/art/ui/assets/item/cloth/prev/{}.png",
    ],
    "title": [
        "https://cnb.cool/SeerAPI/seer-unity-assets/-/git/raw/main/newseer/assets/art/ui/assets/achieve/title/{}.png",
        "https://raw.githubusercontent.com/SeerAPI/seer-unity-assets/refs/heads/main/newseer/assets/art/ui/assets/achieve/title/{}.png",
    ],
}

_ICON_SUBDIRS: dict[str, tuple[str, ...]] = {
    "element": ("element_hd", "element"),
    "mint": ("mintmark", "mint"),
    "gem": ("gem",),
    "suit": ("suit",),
    "eye": ("equip", "eye"),
    "title": ("title",),
}

_extra_icon_roots: list[str] = []
_jinja_envs: dict[str, Any] = {}


def set_icon_root(root: str) -> None:
    r = str(root or "").strip()
    if r and r not in _extra_icon_roots:
        _extra_icon_roots.insert(0, r)


def get_icon_dirs() -> tuple[str, ...]:
    out: list[str] = list(_extra_icon_roots)
    env = os.environ.get("SEER_ICON_DIR", "").strip()
    if env:
        out.append(env)
    try:
        from .seer_paths import find_icon_root
        p = find_icon_root()
        if p:
            out.append(p)
    except Exception:
        pass
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path
        out.append(os.path.join(
            get_astrbot_plugin_data_path(), "astrbot_plugin_seer_info", "icon_assets"
        ))
    except Exception:
        pass
    here = os.path.dirname(os.path.abspath(__file__))
    out.append(os.path.join(
        here, "..", "..", "plugin_data", "astrbot_plugin_seer_info", "icon_assets"
    ))
    return tuple(dict.fromkeys(d for d in out if d))


def local_icon_bytes(kind: str, iid: Any) -> bytes:
    """Read local icon cache `icon_assets/<subkind>/<iid>.png` if present."""
    if iid is None or iid == "":
        return b""
    subs = _ICON_SUBDIRS.get(kind, (kind,))
    for root in get_icon_dirs():
        for sub in subs:
            fp = os.path.join(root, sub, f"{iid}.png")
            try:
                if os.path.isfile(fp) and os.path.getsize(fp) > 200:
                    with open(fp, "rb") as f:
                        return f.read()
            except OSError:
                continue
    return b""


def data_uri(raw: bytes, mime: str = "image/png") -> str:
    if not raw:
        return ""
    return f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"


def flip_horizontal(raw: bytes) -> bytes:
    """Flip portrait horizontally (sync CPU helper, call via asyncio.to_thread)."""
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(raw)).transpose(Image.FLIP_LEFT_RIGHT)
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        return buf.getvalue()
    except Exception:
        return raw


async def fetch_asset(
    session: aiohttp.ClientSession,
    kind: str,
    arg: Any,
    *,
    timeout_sec: float = 12.0,
    min_bytes: int = 120,
    check_local: bool = True,
) -> bytes:
    """Fetch one asset by kind + id (local icon cache first when applicable)."""
    if arg is None or arg == "":
        return b""
    if check_local and kind in _ICON_SUBDIRS:
        local = await asyncio.to_thread(local_icon_bytes, kind, arg)
        if local:
            return local
    for tmpl in ASSET_URLS.get(kind, ()):
        url = tmpl.format(arg)
        try:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=timeout_sec)) as r:
                if r.status == 200:
                    b = await r.read()
                    if b and len(b) > min_bytes:
                        return b
        except Exception:
            continue
    return b""


async def fetch_assets_batch(
    kind: str,
    ids: Iterable[Any],
    *,
    concurrency: int = 12,
    timeout_sec: float = 12.0,
    min_bytes: int = 120,
) -> dict[Any, bytes]:
    """Fetch a batch of unique IDs concurrently with bounded concurrency."""
    unique = list(dict.fromkeys(x for x in ids if x is not None and x != ""))
    if not unique:
        return {}
    sem = asyncio.Semaphore(concurrency)
    out: dict[Any, bytes] = {}
    async with aiohttp.ClientSession() as session:
        async def _one(item: Any) -> None:
            async with sem:
                out[item] = await fetch_asset(
                    session, kind, item, timeout_sec=timeout_sec, min_bytes=min_bytes
                )
        await asyncio.gather(*(_one(x) for x in unique), return_exceptions=True)
    return out


# ---------------------------------------------------------------------------
# Process-wide shared Playwright Chromium host (shared by seer_expert & seer_info)
# Zero cross-plugin import coupling; reference-counted owners + idle auto-reclaim.
# ---------------------------------------------------------------------------
_SHARED_HOST_MODULE = "_seer_shared_browser_host"
_DEFAULT_LAUNCH_ARGS: tuple[str, ...] = (
    "--disable-dev-shm-usage",
    "--no-sandbox",
    "--ignore-gpu-blocklist",
    "--enable-gpu-rasterization",
    "--enable-zero-copy",
    "--disable-features=PaintHolding",
    "--disable-ipc-flooding-protection",
)


def _default_idle_timeout() -> float:
    raw = os.environ.get("SEER_BROWSER_IDLE_SEC", "").strip()
    if raw:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    return 600.0


class _SharedChromiumHost:
    """Single Chromium browser shared across plugins in the same Python process."""

    API_VERSION = 1

    def __init__(self, idle_timeout_sec: float | None = None) -> None:
        self._lock: asyncio.Lock | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._pw: Any = None
        self._browser: Any = None
        self._owners: set[str] = set()
        self._idle_timeout_sec: float = (
            _default_idle_timeout() if idle_timeout_sec is None else max(0.0, float(idle_timeout_sec))
        )
        self._idle_handle: asyncio.TimerHandle | None = None
        self._last_used: float = 0.0
        self._launch_count: int = 0
        self._idle_closes: int = 0

    def _get_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            self._cancel_idle_timer()
            self._loop = loop
            self._lock = asyncio.Lock()
            self._pw = None
            self._browser = None
        assert self._lock is not None
        return self._lock

    def _cancel_idle_timer(self) -> None:
        if self._idle_handle is not None:
            try:
                self._idle_handle.cancel()
            except Exception:
                pass
            self._idle_handle = None

    def _schedule_idle_timer(self) -> None:
        self._cancel_idle_timer()
        if self._idle_timeout_sec <= 0 or self._loop is None:
            return
        try:
            if self._loop.is_closed():
                return
            self._idle_handle = self._loop.call_later(
                self._idle_timeout_sec,
                lambda: asyncio.ensure_future(self._close_if_idle()),
            )
        except Exception:
            self._idle_handle = None

    async def _close_if_idle(self) -> None:
        try:
            async with self._get_lock():
                if self._browser is None:
                    return
                if self._idle_timeout_sec > 0 and (time.monotonic() - self._last_used) >= self._idle_timeout_sec * 0.95:
                    await self._close_unlocked()
                    self._idle_closes += 1
                    logger.info("[render_core] 共享 Chromium 闲置超过 %.0fs，已自动释放内存", self._idle_timeout_sec)
        except RuntimeError:
            pass
        except Exception as exc:
            logger.debug("[render_core] 闲置回收跳过：%s", exc)

    async def acquire(self, owner: str = "seer_expert", launch_args: Iterable[str] | None = None) -> Any:
        from playwright.async_api import async_playwright

        async with self._get_lock():
            if owner:
                self._owners.add(owner)
            self._last_used = time.monotonic()
            self._cancel_idle_timer()
            if self._browser is not None:
                try:
                    if self._browser.is_connected():
                        return self._browser
                except Exception:
                    pass
                await self._close_unlocked()
            args = list(launch_args) if launch_args is not None else list(_DEFAULT_LAUNCH_ARGS)
            self._pw = await async_playwright().start()
            self._browser = await self._pw.chromium.launch(headless=True, args=args)
            self._launch_count += 1
            self._last_used = time.monotonic()
            logger.info("[render_core] 共享 Chromium 已启动（owner=%s，累计启动 %d 次）", owner, self._launch_count)
            return self._browser

    def touch(self, owner: str | None = None) -> None:
        if owner:
            self._owners.add(owner)
        self._last_used = time.monotonic()
        self._schedule_idle_timer()

    async def _close_unlocked(self) -> None:
        self._cancel_idle_timer()
        if self._browser is not None:
            try:
                if self._browser.is_connected():
                    await self._browser.close()
            except Exception:
                pass
            self._browser = None
        if self._pw is not None:
            try:
                await self._pw.stop()
            except Exception:
                pass
            self._pw = None

    async def release(self, owner: str = "seer_expert", *, force: bool = False) -> bool:
        """Release owner reference; close Chromium only when last owner exits (or force=True)."""
        try:
            async with self._get_lock():
                if owner:
                    self._owners.discard(owner)
                if force or not self._owners:
                    await self._close_unlocked()
                    return True
                return False
        except RuntimeError:
            if owner:
                self._owners.discard(owner)
            if force or not self._owners:
                self._browser = None
                self._pw = None
                return True
            return False

    def stats(self) -> dict[str, Any]:
        connected = False
        if self._browser is not None:
            try:
                connected = bool(self._browser.is_connected())
            except Exception:
                connected = False
        return {
            "connected": connected,
            "owners": sorted(self._owners),
            "launch_count": self._launch_count,
            "idle_closes": self._idle_closes,
            "idle_timeout_sec": self._idle_timeout_sec,
        }


def get_shared_browser_host() -> _SharedChromiumHost:
    """Return process-wide shared Chromium host, registering one if absent."""
    mod = sys.modules.get(_SHARED_HOST_MODULE)
    if mod is not None and getattr(mod, "HOST_API_VERSION", 0) >= 1 and getattr(mod, "host", None) is not None:
        return mod.host
    host = _SharedChromiumHost()
    holder = types.ModuleType(_SHARED_HOST_MODULE)
    holder.HOST_API_VERSION = _SharedChromiumHost.API_VERSION
    holder.host = host
    sys.modules[_SHARED_HOST_MODULE] = holder
    return host


class _BrowserManager:
    """Thin adapter delegating to the process-wide shared Chromium host."""

    OWNER = "seer_expert"

    async def get_browser(self) -> Any:
        return await get_shared_browser_host().acquire(self.OWNER)

    def touch(self) -> None:
        get_shared_browser_host().touch(self.OWNER)

    async def close(self, *, force: bool = False) -> None:
        await get_shared_browser_host().release(self.OWNER, force=force)


_BROWSER_MGR = _BrowserManager()


async def close_browser(*, force: bool = False) -> None:
    """Release seer_expert's reference to the shared Chromium instance (call from terminate())."""
    await _BROWSER_MGR.close(force=force)


def render_jinja(tpl_dir: str, tpl_file: str, ctx: dict[str, Any]) -> str:
    """Render a Jinja2 template with `autoescape=True` and cached Environment."""
    import jinja2

    env = _jinja_envs.get(tpl_dir)
    if env is None:
        env = jinja2.Environment(
            loader=jinja2.FileSystemLoader(tpl_dir),
            autoescape=True,
        )
        _jinja_envs[tpl_dir] = env
    return env.get_template(tpl_file).render(**ctx)


async def screenshot_html(
    html: str,
    *,
    viewport_width: int = 900,
    viewport_height: int = 800,
    scale: float = 2.0,
    selector: str = ".wrap",
    image_type: str = "png",
    quality: int | None = None,
    timeout_ms: int = 25000,
    settle_ms: int = 300,
) -> bytes:
    """Screenshot HTML using the shared Playwright Chromium browser."""
    browser = await _BROWSER_MGR.get_browser()
    bctx = await browser.new_context(
        viewport={"width": viewport_width, "height": viewport_height},
        device_scale_factor=scale,
    )
    try:
        page = await bctx.new_page()
        await page.set_content(html, wait_until="networkidle", timeout=timeout_ms)
        if settle_ms > 0:
            await page.wait_for_timeout(settle_ms)
        shot_kw: dict[str, Any] = {}
        if image_type and image_type != "png":
            shot_kw["type"] = image_type
            if quality is not None:
                shot_kw["quality"] = int(quality)
        el = await page.query_selector(selector) if selector else None
        if el:
            return await el.screenshot(**shot_kw)
        return await page.screenshot(full_page=True, **shot_kw)
    finally:
        try:
            await bctx.close()
        except Exception:
            pass
        _BROWSER_MGR.touch()


async def render_template_to_bytes(
    tpl_dir: str,
    tpl_file: str,
    ctx: dict[str, Any],
    *,
    viewport_width: int = 900,
    viewport_height: int = 800,
    scale: float = 2.0,
    selector: str = ".wrap",
    image_type: str = "png",
    quality: int | None = None,
    timeout_ms: int = 25000,
    settle_ms: int = 300,
) -> bytes:
    html = render_jinja(tpl_dir, tpl_file, ctx)
    return await screenshot_html(
        html,
        viewport_width=viewport_width,
        viewport_height=viewport_height,
        scale=scale,
        selector=selector,
        image_type=image_type,
        quality=quality,
        timeout_ms=timeout_ms,
        settle_ms=settle_ms,
    )
