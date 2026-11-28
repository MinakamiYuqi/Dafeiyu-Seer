# -*- coding: utf-8 -*-
"""把「个人展示位 4 只」渲染成一张图。

复用 `render_roster_card` 那套（Jinja2 模板 + Playwright 截图 + 头像 CDN），
只是数据源换成 `seer_showcase`（41298 mode 5），版式换成 2×2 的配装卡。

★ 刻意**不画最终面板六项**：41298 不含套装/称号/战队/目镜，
  算出来的数会比游戏里小一百多点，画上去就是骗人。这里只列**输入**：
  种族、天赋、性格、学习力、三槽刻印（含宝石）。
"""
from __future__ import annotations

import os
import time as _time
from pathlib import Path

import aiohttp

_HERE = os.path.dirname(os.path.abspath(__file__))
_TPL_DIR = os.path.join(_HERE, "templates", "showcase_card")
_TPL_FILE = "template.html.j2"

EV_LABELS = (("hp", "体力"), ("atk", "攻击"), ("def", "防御"),
             ("sp_atk", "特攻"), ("sp_def", "特防"), ("spd", "速度"))


def _lookup_factory(db_path: Path | None):
    import sqlite3

    try:                                   # 插件内
        from .seer_showcase import _seerapi_path
    except ImportError:                    # 独立脚本 / 测试
        from seer_showcase import _seerapi_path

    path = db_path or _seerapi_path()
    if path is None:
        # 别静默画一张「全是 #pid、没有头像」的图 —— 2026-11-28 就是这样
        # 让 bot 看到 `#4000（4000）` 和一排空头像。
        raise RuntimeError("render_showcase_card 找不到 seerapi.sqlite，名字和头像都拿不到")
    con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)

    def lookup(pid: int, skin_id: int = 0) -> dict:
        """pid + skinId → 名字/头像资源/种族。

        ★ 2026-11-28 补：原来这里写死 `"skin": None`，所以展示位图**永远显示原皮**。
          41298 的第 [2] 个 u32 就是 skinId，`seer_showcase.parse_showcase` 早就存下来了，
          只是这边没用。皮肤资源 `pet_skin.resource_id` 形如 1400xxx。
        """
        if con is None:
            return {}
        try:
            row = con.execute(
                "select name, resource_id from pet where id=?", (int(pid),)).fetchone()
        except sqlite3.Error:
            return {}
        if not row:
            return {}
        name, rid = row[0], row[1]
        base = None
        try:
            base = con.execute(
                "select hp,atk,def,sp_atk,sp_def,spd from pet_base_stats where id=?",
                (int(pid),)).fetchone()
        except sqlite3.Error:
            base = None
        skin = None
        sid = int(skin_id or 0)
        if sid and sid < 100000:
            try:
                sr = con.execute(
                    "select name, resource_id from pet_skin where id=?", (sid,)).fetchone()
            except sqlite3.Error:
                sr = None
            if sr and sr[1]:
                skin = {"resource_id": int(sr[1]), "name": sr[0]}
        return {"name": name, "resource_id": rid or pid, "skin": skin, "base": base}

    def close():
        if con is not None:
            con.close()

    return lookup, close


async def render_showcase_card(data: dict, *, db_path: Path | None = None,
                               viewport_width: int = 940,
                               timeout_ms: int = 20000) -> bytes:
    import jinja2
    from playwright.async_api import async_playwright

    try:                                   # 插件内
        from .render_roster_card import _data_uri, _fetch_head
    except ImportError:                    # 独立脚本 / 测试
        from render_roster_card import _data_uri, _fetch_head

    lookup, close = _lookup_factory(db_path)
    try:
        cards = []
        for p in data.get("pets") or []:
            pid = int(p.get("pid") or 0)
            sid = int(p.get("skin_id") or 0)
            meta = lookup(pid, sid) or {}
            sk = meta.get("skin") or {}
            base = meta.get("base") or (None,) * 6
            evs = [{"label": lbl, "v": int((p.get("ev") or {}).get(k, 0))}
                   for k, lbl in EV_LABELS]
            marks = []
            for m in p.get("marks") or []:
                marks.append({
                    "slot": m.get("slot") or "",
                    "name": m.get("name") or "空",
                    "lv": m.get("lv") or 0,
                    "gem": m.get("gem") or "",
                    "empty": not bool(m.get("id")),
                })
            cards.append({
                "name": p.get("name") or f"#{p.get('pid')}",
                "pid": p.get("pid"),
                "lv": p.get("lv"),
                "dv": p.get("dv"),
                "nature": (p.get("nature") or {}).get("name") or "",
                "nature_des": (p.get("nature") or {}).get("des") or "",
                "evs": evs,
                "ev_total": p.get("ev_total") or 0,
                "marks": marks,
                "base": list(base) if base and base[0] is not None else [],
                "head": "",
                "has_skin": bool(sk.get("resource_id")),
                "skin_name": str(sk.get("name") or ""),
                # 皮肤有头像就用皮肤的（1400xxx），否则回本体
                "headRid": int(sk.get("resource_id") or meta.get("resource_id") or pid or 0),
            })

        async with aiohttp.ClientSession() as s:
            for c in cards:
                raw = await _fetch_head(s, c["headRid"])
                c["head"] = _data_uri(raw) if raw else ""

        ctx = {
            "target": data.get("target"),
            "time": _time.strftime("%Y-%m-%d %H:%M", _time.localtime(
                int(data.get("queriedAt") or _time.time()))),
            "cards": cards,
        }
        env = jinja2.Environment(loader=jinja2.FileSystemLoader(_TPL_DIR), autoescape=False)
        html = env.get_template(_TPL_FILE).render(**ctx)

        async with async_playwright() as pw:
            browser = await pw.chromium.launch()
            try:
                bctx = await browser.new_context(
                    viewport={"width": viewport_width, "height": 800},
                    device_scale_factor=2)
                page = await bctx.new_page()
                await page.set_content(html, wait_until="networkidle", timeout=timeout_ms)
                await page.wait_for_timeout(400)
                el = await page.query_selector(".wrap")
                return await el.screenshot() if el else await page.screenshot(full_page=True)
            finally:
                await browser.close()
    finally:
        close()


async def render_showcase_to_file(data: dict, out_path: str, *,
                                  db_path: Path | None = None) -> str:
    png = await render_showcase_card(data, db_path=db_path)
    with open(out_path, "wb") as f:
        f.write(png)
    return out_path
