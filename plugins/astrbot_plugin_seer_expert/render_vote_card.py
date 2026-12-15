# -*- coding: utf-8 -*-
"""巅峰圣战投票榜渲染：票数列表 → Jinja2 → Playwright 截图。

和 render_pool_card.py / render_tier_list.py 同一套架构
（aiohttp 下载 → base64 内嵌 → jinja2 → playwright 截图），
模板在 templates/vote_card/。

数据来源：headless 的 cmd_vote（游戏协议 cmd 4481 GET_DAILY_RANK_INFO）
    key=191 → 限制池（限2），取前 20
    key=192 → 准限制池（限3），取前 30
    响应 = u32 count + count × (u32 精灵id + i32 票数 + 16B 占位)
    ★ 那个 16 字节服务端不填（全零），所以榜项是**精灵**不是玩家。

2026-11-14 实测：
    20261030 期 → key=191 有数据（20 条），key=192 空
    20261106 期 → key=192 有数据（30 条），key=191 空
    → **限2 和限3 是交替投票的**，看一期只能看到一个池子。
"""
from __future__ import annotations

import base64
import logging
import os
import time as _time

import aiohttp

logger = logging.getLogger(__name__)

_HERE = os.path.dirname(os.path.abspath(__file__))
_TPL_DIR = os.path.join(_HERE, "templates", "vote_card")
_TPL_FILE = "template.html.j2"

# 头像源（和 service.py 的 PetHeadImageGetter 一致）
_HEAD_SRC = [
    "https://newseer.61.com/web/monster/head/{}.png",
    "https://cnb.cool/SeerAPI/seer-unity-assets/-/git/raw/main/"
    "newseer/assets/art/ui/assets/pet/head/{}.png",
    "https://raw.githubusercontent.com/SeerAPI/seer-unity-assets/refs/heads/main/"
    "newseer/assets/art/ui/assets/pet/head/{}.png",
]

# 池子标签
VOTE_LABELS = {191: "限制池（限2）", 192: "准限制池（限3）"}


def _data_uri(raw: bytes, mime: str = "image/png") -> str:
    return "data:%s;base64,%s" % (mime, base64.b64encode(raw).decode())


async def _fetch_head(session: aiohttp.ClientSession, rid) -> bytes:
    if not rid:
        return b""
    for tmpl in _HEAD_SRC:
        try:
            async with session.get(tmpl.format(rid), timeout=aiohttp.ClientTimeout(total=12)) as r:
                if r.status == 200:
                    data = await r.read()
                    if data and len(data) > 200:
                        return data
        except Exception:
            continue
    return b""


def _pick_scale(total: int) -> float:
    if total <= 12:
        return 2.0
    if total <= 24:
        return 1.8
    return 1.5


def _fmt_sub_key(sub_key: int) -> str:
    """20261030 → 2026-10-30"""
    s = str(sub_key)
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return s or "未标注"


#: 卡片版号。**改动了卡片结构/文案就把这个日期改掉** —— 图脚会印出来，
#: 这样「跑的是新版还是旧版」不用猜、不用翻代码，看一眼图就知道。
#: （2026-12-10 加：为这个跟 bot 来回扯了两轮，值。）
CARD_REV = "2026-12-10a"


async def render_vote_card(
    key: int,
    rows: list[dict],
    *,
    sub_key: int = 0,
    lookup,
    title: str = "",
    note: str = "",
    cutoff: int = 0,
    bound: int = 0,
    window_text: str = "",
    window_label: str = "本期",
    stamp: str = "",
    viewport_width: int = 820,
    timeout_ms: int = 30000,
) -> bytes:
    """画一张投票榜。

    参数
    ----
    key : 191（限2）或 192（限3）
    rows : headless cmd_vote 的输出，每项 {"id", "name", "score"}
    sub_key : 期次（20261030 这种），只用于标题显示
    lookup : callable(pid) -> dict | None，返回 {"name", "resource_id"}
    note : 底部说明（例如「本期只投限2，限3 在上一期」）
    cutoff : 「必定进池」的分界。限2 传 6、限3 传 15 —— 官方原文：前 6 / 前 15
             **必定进池**，再往后「根据环境表现决定」。0 = 不画分界。
    bound : 「待定区」的上界。限2 传 12、限3 传 25 —— 官方原文只把 7~12 / 16~25
             列入「按表现决定」，**再往后本轮不参与**。超出的行画成灰的。0 = 不灰。
    window_text : 本期起止（如「12-04 12:00 ~ 12-10 00:00（已结束）」），空则不显示
    stamp : 采集时刻，放进标题区（比藏页脚显眼）
    """
    import jinja2
    from playwright.async_api import async_playwright

    label = VOTE_LABELS.get(key, f"key={key}")
    ordered = sorted(rows or [], key=lambda r: -(r.get("score") or 0))
    top = max((r.get("score") or 0) for r in ordered) if ordered else 0

    items = []
    for i, r in enumerate(ordered, 1):
        pid = r.get("id")
        meta = None
        try:
            meta = lookup(pid) if pid is not None else None
        except Exception:
            meta = None
        meta = meta or {}
        rid = int(meta.get("resource_id") or 0) or (int(pid) if pid else 0)
        score = int(r.get("score") or 0)
        items.append({
            "rank": i,
            "name": meta.get("name") or r.get("name") or (f"#{rid}" if rid else "?"),
            "score": score,
            "pct": round(score * 100.0 / top, 1) if top else 0,
            "img": "",
            "rid": rid,
        })

    try:
        from .render_core import data_uri as _du, fetch_assets_batch, render_template_to_bytes
    except ImportError:  # pragma: no cover
        from render_core import data_uri as _du, fetch_assets_batch, render_template_to_bytes

    fetched = await fetch_assets_batch(
        "head", [it["rid"] for it in items if it.get("rid")], concurrency=12, timeout_sec=12.0, min_bytes=200
    )
    for it in items:
        raw = fetched.get(it["rid"], b"")
        it["img"] = _du(raw) if raw else ""

    ctx = {
        "title": title or f"巅峰圣战投票 · {label}",
        "subtitle": f"{_fmt_sub_key(sub_key)} 期｜共 {len(items)} 项",
        "window_text": window_text,
        "window_label": window_label or "本期",
        "stamp": stamp or _time.strftime("%Y-%m-%d %H:%M"),
        "cutoff": int(cutoff or 0),
        "bound": int(bound or 0),
        "note": note or "",
        "rows": items,
        "footer_left": f"游戏内日榜 (cmd 4481) · 玩家投票结果 · v{CARD_REV}",
        "footer_right": "",
    }

    scale = _pick_scale(len(items))
    logger.info("[vote_card] key=%s：%d 项 → DPR %.1f", key, len(items), scale)

    data = await render_template_to_bytes(
        _TPL_DIR,
        _TPL_FILE,
        ctx,
        viewport_width=viewport_width,
        viewport_height=800,
        scale=scale,
        image_type="jpeg",
        quality=90,
        timeout_ms=timeout_ms,
        settle_ms=300,
    )

    logger.info("[vote_card] 出图 %d KB", len(data) // 1024)
    return data


async def render_vote_card_to_file(key: int, rows: list[dict], *, out_path: str, **kw) -> str:
    data = await render_vote_card(key, rows, **kw)
    with open(out_path, "wb") as f:
        f.write(data)
    return out_path
