# -*- coding: utf-8 -*-
"""配置图渲染：config_view → Jinja2(autoescape) → 共享 Playwright 截图。"""
from __future__ import annotations

import asyncio
import os
import tempfile

import aiohttp

try:
    from .render_core import (
        data_uri as _data_uri,
        fetch_asset as _fetch,
        flip_horizontal as _flip,
        local_icon_bytes as _local_icon,
        render_template_to_bytes,
        set_icon_root,
    )
except ImportError:  # pragma: no cover
    from render_core import (
        data_uri as _data_uri,
        fetch_asset as _fetch,
        flip_horizontal as _flip,
        local_icon_bytes as _local_icon,
        render_template_to_bytes,
        set_icon_root,
    )

_HERE = os.path.dirname(os.path.abspath(__file__))
_TPL_DIR = os.path.join(_HERE, "templates", "config_card")
_TPL_FILE = "template.html.j2"
_MASCOT = os.path.join(_TPL_DIR, "mascot.png")
_MASCOT_URI_CACHE: str | None = None


def _get_mascot_uri() -> str:
    global _MASCOT_URI_CACHE
    if _MASCOT_URI_CACHE is None:
        if os.path.isfile(_MASCOT):
            with open(_MASCOT, "rb") as f:
                _MASCOT_URI_CACHE = _data_uri(f.read())
        else:
            _MASCOT_URI_CACHE = ""
    return _MASCOT_URI_CACHE


async def render_config_card(view: dict, *, viewport_width: int = 1040,
                             timeout_ms: int = 20000) -> bytes:
    """把 config_view() 的结果渲染成 PNG。返回图片字节。"""
    pet = view.get("pet") or {}
    res_id = pet.get("resource_id") or pet.get("id")
    mintmarks = view.get("mintmarks") or []
    eq = view.get("equipment") or {}

    # ① 并发拉取全部图片素材（替代串行循环）
    async with aiohttp.ClientSession() as s:
        tasks: list = [
            _fetch(s, "head", res_id, timeout_sec=15),
            _fetch(s, "body", res_id, timeout_sec=15),
        ]
        mm_tasks = []
        for mm in mintmarks:
            mm_tasks.append(_fetch(s, "mint", mm.get("id"), timeout_sec=15))
            g = mm.get("gem")
            mm_tasks.append(_fetch(s, "gem", g.get("id") if g else None, timeout_sec=15))

        eq_items = [(eq.get("suit"), "suit"), (eq.get("eye"), "eye"), (eq.get("title"), "title")]
        eq_tasks = [
            _fetch(s, kind, blk.get("id") if blk else None, timeout_sec=15)
            for blk, kind in eq_items
        ]

        results = await asyncio.gather(*tasks, *mm_tasks, *eq_tasks, return_exceptions=True)

    def _ok(val) -> bytes:
        return val if isinstance(val, (bytes, bytearray)) else b""

    head_b = _ok(results[0])
    body_b = _ok(results[1])
    pet["head_img"] = _data_uri(head_b) if head_b else ""
    pet["body_img"] = _data_uri(await asyncio.to_thread(_flip, body_b)) if body_b else ""

    idx = 2
    for mm in mintmarks:
        raw = _ok(results[idx]); idx += 1
        graw = _ok(results[idx]); idx += 1
        mm["icon"] = _data_uri(raw) if raw else ""
        g = mm.get("gem")
        if g and g.get("id"):
            g["icon"] = _data_uri(graw) if graw else ""

    for blk, _kind in eq_items:
        raw = _ok(results[idx]); idx += 1
        if not blk:
            continue
        blk["icon"] = _data_uri(raw) if raw else ""
        txt = str(blk.get("text") or "")
        blk["short"] = (txt[:60] + "…") if len(txt) > 60 else txt

    # ② 组装上下文 & 渲染
    notes_all = view.get("notes") or []
    ctx = {
        "pet": pet,
        "base": view.get("base") or {},
        "extra": view.get("extra") or {},
        "battle": view.get("battle") or [],
        "mintmarks": mintmarks,
        "equipment_list": [eq.get("suit") or {}, eq.get("eye") or {}, eq.get("title") or {}],
        "total": view.get("total"),
        "warn": view.get("warn") or [],
        "notes": [n for n in notes_all if not n.startswith("已叠加")],
        "extra_line": next((n for n in notes_all if n.startswith("已叠加")), ""),
        "mascot": await asyncio.to_thread(_get_mascot_uri),
    }

    return await render_template_to_bytes(
        _TPL_DIR,
        _TPL_FILE,
        ctx,
        viewport_width=viewport_width,
        viewport_height=800,
        scale=2.0,
        timeout_ms=timeout_ms,
        settle_ms=350,
    )


async def render_to_tempfile(view: dict, *, viewport_width: int = 1040) -> str:
    """渲染并写到临时文件，返回路径（给 bot 发图用）。"""
    data = await render_config_card(view, viewport_width=viewport_width)
    fd, path = tempfile.mkstemp(prefix="seer_config_", suffix=".png")
    os.close(fd)
    with open(path, "wb") as f:
        f.write(data)
    return path
