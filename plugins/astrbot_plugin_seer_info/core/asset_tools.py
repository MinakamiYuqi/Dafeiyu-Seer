# -*- coding: utf-8 -*-
"""素材 ID 解析、属性组合图标解析与道具图标缓存服务（从 seer_info/main.py 抽离）。"""
from __future__ import annotations

import json
import os
import re
from typing import Any, Callable

from astrbot.api import logger

_item_dir_cache: dict[str, str] | None = None

ITEM_ICON_SUBDIRS: tuple[str, ...] = (
    "doodle",
    "cloth",
    "petitem",
    "skillstone",
    "throw",
    "userinfo",
    "glasses",
)


def item_icon_dir(data_dir: str, rid: int) -> str:
    global _item_dir_cache
    if _item_dir_cache is None:
        _item_dir_cache = {}
        try:
            p = os.path.join(data_dir, "item_icon_dirs.json")
            if os.path.isfile(p):
                with open(p, encoding="utf-8") as f:
                    _item_dir_cache = json.load(f)
                logger.info("[seer_asset] 道具图标目录表已加载 %d 条", len(_item_dir_cache))
        except Exception as exc:  # noqa: BLE001
            logger.debug("[seer_asset] 读 item_icon_dirs.json 失败: %s", exc)
    return _item_dir_cache.get(str(rid), "")


def cache_item_icon(data_dir: str, sub: str, rid: int, data: bytes) -> None:
    """把下载到的道具图标原子写进 icon_assets/item/{sub}/{rid}.png。"""
    try:
        dst_dir = os.path.join(data_dir, "icon_assets", "item", sub)
        os.makedirs(dst_dir, exist_ok=True)
        dst = os.path.join(dst_dir, f"{rid}.png")
        tmp = dst + ".tmp"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, dst)
        logger.debug("[seer_asset] 道具图标已缓存：item/%s/%s.png（%d 字节）", sub, rid, len(data))
    except Exception as exc:  # noqa: BLE001
        logger.debug("[seer_asset] 缓存道具图标失败（不影响本次出图）：%s", exc)


async def fetch_item_icon(data_dir: str, rid: int) -> tuple[bytes | None, str]:
    """道具图标：先按已知子目录直连，失败再按序探测并落地缓存。"""
    import httpx

    base = (
        "https://cnb.cool/SeerAPI/seer-unity-assets/-/git/raw/main/"
        "newseer/assets/art/ui/assets/item/{}/icon/{}.png"
    )
    known = item_icon_dir(data_dir, rid)
    order: list[str] = []
    if known:
        order.append(known)
    for s in ITEM_ICON_SUBDIRS:
        if s not in order:
            order.append(s)

    async with httpx.AsyncClient(timeout=15, follow_redirects=True) as client:
        for sub in order:
            try:
                r = await client.get(base.format(sub, rid))
                if r.status_code == 200 and len(r.content) > 100:
                    cache_item_icon(data_dir, sub, rid, r.content)
                    return r.content, ("在线·" + sub)
            except Exception:  # noqa: BLE001
                continue
    return None, ""


def resolve_asset_id(
    key: str,
    target: str,
    resolve_pets_fn: Callable[[str], tuple[list[Any], Any]],
) -> tuple[int | None, str]:
    """素材名/编号 → 主键 ID。返回 (id, 错误说明)。"""
    from ..data import db_manager

    target = str(target or "").strip().lstrip("#").strip()
    name = target

    if key in ("pet_body", "pet_head"):
        pets, _matched = resolve_pets_fn(target)
        if not pets:
            return None, f"没认出精灵「{target}」"
        if len(pets) > 1:
            names = "、".join(f"{p.name}({p.id})" for p in pets[:5])
            return None, f"「{target}」匹配到多只：{names}。请说得更具体。"
        return int(pets[0].id), ""

    sess = db_manager.get_all_sessions().get("seerapi")
    if sess is None:
        return None, "seerapi 数据库还没加载完"

    table_map = {
        "suit": ("suit", "name", "id"),
        "equip": ("equip", "name", "id"),
        "title": ("title_part", "name", "id"),
        "battle_effect": ("battle_effect", "name", "id"),
    }
    try:
        from sqlalchemy import text as _text
    except Exception:
        return None, "sqlalchemy 不可用"

    if key == "mintmark_icon":
        if name.isdigit():
            try:
                row = sess.execute(
                    _text("select name from mintmark where id = :i"),
                    {"i": int(name)},
                ).fetchone()
                if row:
                    return int(name), ""
            except Exception:  # noqa: BLE001
                pass
        try:
            exact = sess.execute(
                _text("select id, name, rarity_id from mintmark where name = :n"),
                {"n": name},
            ).fetchall()
            if len(exact) == 1:
                return int(exact[0][0]), ""
            if len(exact) > 1:
                cands = "、".join(f"#{r[0]}" for r in exact[:8])
                tail = "…" if len(exact) > 8 else ""
                return None, (
                    f"「{name}」有 {len(exact)} 个同名刻印：{cands}{tail}。"
                    "**它们图标各不相同**，让群友报一个编号，再用那个编号查一次就能拿到对应的图。"
                )
            rows = sess.execute(
                _text("select id, name from mintmark where name like :n limit 6"),
                {"n": f"%{name}%"},
            ).fetchall()
            if not rows:
                return None, f"库里没有叫「{name}」的刻印"
            if len(rows) > 1:
                names = "、".join(f"{r[1]}({r[0]})" for r in rows[:6])
                return None, f"「{name}」匹配到多个刻印：{names}。请说得更具体。"
            return int(rows[0][0]), ""
        except Exception as exc:  # noqa: BLE001
            return None, f"查 mintmark 出错：{type(exc).__name__}: {exc}"

    if key == "item":
        if name.isdigit():
            try:
                row = sess.execute(
                    _text("select id from item where id = :i"),
                    {"i": int(name)},
                ).fetchone()
                if row:
                    return int(row[0]), ""
            except Exception:  # noqa: BLE001
                pass
        try:
            rows = sess.execute(
                _text("select id, name from item where name = :n limit 6"),
                {"n": name},
            ).fetchall()
            if len(rows) == 1:
                return int(rows[0][0]), ""
            if len(rows) > 1:
                cands = "、".join(f"{r[1]}({r[0]})" for r in rows[:6])
                return None, f"「{name}」匹配到多个道具：{cands}。请说得更具体。"
            rows = sess.execute(
                _text("select id, name from item where name like :n limit 6"),
                {"n": f"%{name}%"},
            ).fetchall()
            if not rows:
                return None, f"库里没有叫「{name}」的道具"
            if len(rows) > 1:
                cands = "、".join(f"{r[1]}({r[0]})" for r in rows[:6])
                return None, f"「{name}」匹配到多个道具：{cands}。请说得更具体。"
            return int(rows[0][0]), ""
        except Exception as exc:  # noqa: BLE001
            return None, f"查 item 出错：{type(exc).__name__}: {exc}"

    if key in table_map:
        tbl, name_col, id_col = table_map[key]
        if name.isdigit():
            try:
                row = sess.execute(
                    _text(f"select {name_col} from {tbl} where {id_col} = :i"),
                    {"i": int(name)},
                ).fetchone()
                if row:
                    return int(name), ""
            except Exception:  # noqa: BLE001
                pass
        try:
            rows = sess.execute(
                _text(f"select {id_col}, {name_col} from {tbl} where {name_col} like :n limit 5"),
                {"n": f"%{target}%"},
            ).fetchall()
        except Exception as exc:  # noqa: BLE001
            return None, f"查 {tbl} 出错：{type(exc).__name__}: {exc}"
        if not rows:
            return None, f"库里没有叫「{target}」的{tbl}"
        if len(rows) > 1:
            names = "、".join(f"{r[1]}({r[0]})" for r in rows)
            return None, f"「{target}」匹配到多条：{names}。请说得更具体。"
        return int(rows[0][0]), ""

    if key == "soulmark":
        try:
            pets, _ = resolve_pets_fn(target)
            if not pets:
                return None, f"没认出精灵「{target}」"
            pid = int(pets[0].id)
            rows = sess.execute(
                _text(
                    "select icon_id from soulmark_icon "
                    "where pet_id = :p and icon_id is not null limit 1"
                ),
                {"p": pid},
            ).fetchall()
            if not rows or rows[0][0] is None:
                return None, (
                    f"「{pets[0].name}」没有收录魂印图标"
                    f"（soulmark_icon 里 pet_id={pid} 没有对应条目）"
                )
            return int(rows[0][0]), ""
        except Exception as exc:  # noqa: BLE001
            return None, f"查魂印图标出错：{type(exc).__name__}: {exc}"

    if key == "signbuff":
        try:
            rows = sess.execute(
                _text("select icon, tag from buff where tag like :n order by id limit 5"),
                {"n": f"%{target}%"},
            ).fetchall()
            if not rows:
                return None, f"没有「{target}」对应的 buff 图标"
            raw = str(rows[0][0] or "").strip().strip("[]").strip()
            if not raw:
                return None, (
                    f"【{target}】在 buff 表里有条目，但官方没给它图标编号（icon 是空值）"
                )
            return int(raw), ""
        except Exception as exc:  # noqa: BLE001
            return None, f"查 buff 出错：{type(exc).__name__}: {exc}"

    return None, f"不支持的素材类型：{key}"


def resolve_element_icon_id(
    target: str,
    resolve_pets_fn: Callable[[str], tuple[list[Any], Any]],
) -> tuple[int | None, str, str]:
    """属性（系别）图标解析：返回 (组合编号, 显示名, 错误说明)。"""
    from ..data import db_manager

    sess = db_manager.get_all_sessions().get("seerapi")
    if sess is None:
        return None, "", "seerapi 数据库还没加载完"
    try:
        from sqlalchemy import text as _text
    except Exception:
        return None, "", "sqlalchemy 不可用"

    name = (target or "").strip()
    if not name:
        return None, "", "要哪只精灵（或哪个属性）的图标？"

    if name.isdigit():
        n = int(name)
        row = sess.execute(
            _text("select name from element_type_combination where id = :i"),
            {"i": n},
        ).fetchone()
        if row:
            return n, f"组合 {n} · {row[0]}", ""
        prow = sess.execute(
            _text("select name, type_id from pet where id = :i"),
            {"i": n},
        ).fetchone()
        if prow and prow[1] is not None:
            combo = sess.execute(
                _text("select name from element_type_combination where id = :t"),
                {"t": int(prow[1])},
            ).fetchone()
            if combo:
                return int(prow[1]), f"{prow[0]}（精灵 {n}）· {combo[0]}", ""
        return None, "", f"编号 {n} 既不是属性组合编号（1~226），也不是库里收录的精灵编号。"

    try:
        combos = sess.execute(
            _text("select id, name, primary_id, secondary_id from element_type_combination")
        ).fetchall()
        etypes = {
            int(r[0]): str(r[1])
            for r in sess.execute(_text("select id, name from element_type")).fetchall()
        }
    except Exception as exc:  # noqa: BLE001
        return None, "", f"读属性组合表出错：{type(exc).__name__}: {exc}"

    def _squash(s: str) -> str:
        return re.sub(r"[\s·,，/、・]+", "", str(s))

    want = _squash(name)
    single: dict[str, tuple[int, str]] = {}
    dual: dict[str, tuple[int, str]] = {}
    for cid, cname, p1, p2 in combos:
        key = _squash(cname)
        if p2 is None:
            single[key] = (int(cid), str(cname))
        else:
            dual[key] = (int(cid), str(cname))
            n1 = etypes.get(int(p1), "")
            n2 = etypes.get(int(p2), "")
            if n1 and n2:
                dual.setdefault(n2 + n1, (int(cid), str(cname)))

    hit = single.get(want) or dual.get(want)
    if hit:
        return hit[0], hit[1], ""

    try:
        pets, _matched = resolve_pets_fn(name)
    except Exception as exc:  # noqa: BLE001
        return None, "", f"解析精灵名出错：{type(exc).__name__}: {exc}"
    if not pets:
        all_types = "、".join(
            str(r[0])
            for r in sess.execute(
                _text(
                    "select name from element_type_combination "
                    "where secondary_id is null order by id"
                )
            ).fetchall()
        )
        return None, "", f"「{name}」既不是属性名，也认不出是哪只精灵。属性名可以试：{all_types}"
    if len(pets) > 1:
        names = "、".join(f"{p.name}({p.id})" for p in pets[:5])
        return None, "", f"「{name}」匹配到多只：{names}。请说得更具体。"

    pet = pets[0]
    try:
        row = sess.execute(
            _text("select name, type_id from pet where id = :i"),
            {"i": int(pet.id)},
        ).fetchone()
    except Exception as exc:  # noqa: BLE001
        return None, "", f"查 pet.type_id 出错：{type(exc).__name__}: {exc}"
    if not row or row[1] is None:
        return None, "", f"【{pet.name}】在 pet 表里没有登记属性（type_id 为空）"

    cid = int(row[1])
    cmb = sess.execute(
        _text("select name from element_type_combination where id = :t"),
        {"t": cid},
    ).fetchone()
    if not cmb:
        return None, "", f"【{pet.name}】的 type_id={cid} 在属性组合表里查不到"
    return cid, f"{pet.name} · {cmb[0]}", ""
