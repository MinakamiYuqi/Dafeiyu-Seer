# -*- coding: utf-8 -*-
"""刻印与装备（套装/称号/目镜）查询和横向对比服务（从 main.py 抽离）。"""
from __future__ import annotations

import unicodedata
from typing import Any


def format_mintmark_report(
    kb: Any,
    keyword: str,
    *,
    pet: str = "",
    db_missing_msg: str = "",
) -> str:
    """格式化刻印查询（支持系列展开、精灵流派自动分流、成对版本并列、隐藏数值）。"""
    kw = str(keyword or "").strip()
    if not kw:
        return "请给出刻印名，例如「圣战无限」。"

    pet_style = ""
    pet_name = str(pet or "").strip()
    if pet_name:
        try:
            hits = kb.find_pets(pet_name, limit=1)
            if hits:
                pet_style = kb.pick_style_by_stats(hits[0][1])
                pet_name = hits[0][1]
        except Exception:
            pet_style = ""

    # ① 系列展开（≥4 个不同名字视为系列）
    try:
        series_rows = kb.mint_series(kw) or []
    except Exception:  # noqa: BLE001
        series_rows = []
    if len({r.get("name") for r in series_rows}) >= 4:
        seen: dict[str, dict] = {}
        for r in series_rows:
            nm = str(r.get("name") or "")
            if nm and nm not in seen:
                seen[nm] = r
        lines = [f"【刻印·{kw}（系列 {len(seen)} 种）】"]
        for nm, r in sorted(seen.items()):
            v = r.get("vals") or {}
            txt = "，".join(
                f"{cn}{int(v.get(k) or 0)}"
                for k, cn in (
                    ("atk", "攻"),
                    ("def", "防"),
                    ("sp_atk", "特攻"),
                    ("sp_def", "特防"),
                    ("spd", "速"),
                    ("hp", "体"),
                )
                if int(v.get(k) or 0)
            )
            tot = sum(int(x or 0) for x in v.values())
            lines.append(f"- {nm}：{txt or '无数值'}｜{tot}")

        pairs: list[tuple[str, str]] = []
        by_vals: dict[tuple[int, int, int, int], list[tuple[str, int, int]]] = {}
        for nm2, r2 in seen.items():
            v2 = r2.get("vals") or {}
            key = (
                int(v2.get("def") or 0),
                int(v2.get("sp_def") or 0),
                int(v2.get("spd") or 0),
                int(v2.get("hp") or 0),
            )
            by_vals.setdefault(key, []).append(
                (nm2, int(v2.get("atk") or 0), int(v2.get("sp_atk") or 0))
            )
        for grp in by_vals.values():
            if len(grp) != 2:
                continue
            (n1, a1, s1), (n2, a2, s2) = grp
            if a1 and s2 and not s1 and not a2:
                pairs.append((n1, n2))
            elif a2 and s1 and not a1 and not s2:
                pairs.append((n2, n1))
        if pairs:
            ptxt = "、".join(f"{a}（物攻）↔ {b}（特攻）" for a, b in pairs)
            lines.append("")
            lines.append(f"※ 成对的是同一系列的物攻版/特攻版，按精灵流派选：{ptxt}")
        return "\n".join(lines)

    # ② 手册优先（含隐藏数值）
    try:
        manual = kb.mintmark_manual_search(kw, 5, style=pet_style) or []
    except Exception:
        manual = []
    if manual:
        lines = [f"【刻印·{kw}（手册）】"]
        for r in manual:
            name = r["name"]
            tag = ""
            if "α" in name or "β" in name:
                tag = "（进阶/升级版，α 打不出来就说「进阶版」或用 a 代替）"
            if r.get("hide"):
                tag += "（隐藏刻印）"
            cn = r.get("corner")
            if cn:
                tag += f"（{cn}角）"
            elif r.get("kind"):
                tag += f"（{r['kind']}）"
            lines.append(f"- {name}{tag}")
            if r.get("effect") and not cn:
                lines.append(f"    效果：{r['effect']}")
            lines.append(f"    满级：{kb._fmt_attrs(r['max'], 0)}")
            extra_txt = kb._fmt_attrs(r["extra"], 0)
            if extra_txt != "（无）":
                lines.append(f"    隐藏额外：{extra_txt}")
            lines.append(
                f"    合计：可见满级 {r['total']} → 含隐藏 {r['total_with_extra']}"
            )
            try:
                pair = kb.mint_paired_version(name)
            except Exception:
                pair = ""
            if pair:
                v = r["max"]
                kind = (
                    "物攻版"
                    if (v[0] > 0 and v[2] == 0)
                    else ("特攻版" if (v[2] > 0 and v[0] == 0) else "")
                )
                if pet_style:
                    lines.append(
                        f"    （已按「{pet_name}」的流派选了这版；要另一版直说）"
                    )
                else:
                    pv = kb.mint_vals(pair) or {}
                    pvals = pv.get("vals") or {}
                    if pvals:
                        ptxt = "，".join(
                            f"{kb._STAT_CN.get(k, k)}{int(pvals.get(k) or 0)}"
                            for k in ("atk", "def", "sp_atk", "sp_def", "spd", "hp")
                            if int(pvals.get(k) or 0)
                        )
                        lines.append(
                            f"    ★ 另一版（{pair}）：{ptxt}｜合计 {sum(int(x or 0) for x in pvals.values())}"
                        )
                    lines.append(
                        f"    ⚠ 上面这条是{kind}。**特攻精灵用另一版，物攻精灵用这条** ——"
                        f"不确定就把精灵名带上重问（pet=精灵名）"
                    )
        lines.append(
            "（本地库已有隐藏数值，直接以此为准；已按含隐藏合计数排序，不要再联网查）"
        )
        return "\n".join(lines)

    # ③ SeerAPI 兜底
    if db_missing_msg:
        return db_missing_msg
    rows = kb.mintmark_search(kw, 5)
    if not rows:
        return (
            f"刻印库里没有匹配「{kw}」的记录。"
            "换个写法（去掉「之/专属/全能」，或用「进阶版」代替 α）再试，不要联网搜索。"
        )
    lines = [f"【刻印·{kw}（本库 desc，未含隐藏值）】"]
    for r in rows:
        total = r.get("total") or 0
        name = str(r["name"])
        tag = "（进阶/升级版）" if ("α" in name or "β" in name) else ""
        lines.append(f"- {name}：{r['desc']}｜可见合计 {total}{tag}")
    lines.append("（此条来自 SeerAPI，缺额外/隐藏数值；如需完整数值可再问一次换个写法）")
    return "\n".join(lines)


def format_equip_report(kb: Any, target: str) -> str:
    """查单件套装/称号/目镜的六项具体加成与原文。"""
    t = str(target or "").strip()
    if not t:
        return "给个名字：套装 / 称号 / 目镜都行（「圣芒」「神话」「漫游者-AH」）"
    stat_cn = getattr(kb, "_STAT_CN", {}) or {}
    tried = []
    for kind, fn in (
        ("套装", kb.lookup_suit),
        ("称号", kb.lookup_title),
        ("目镜", kb.lookup_eyepiece),
    ):
        try:
            info = fn(t) or {}
        except Exception as exc:  # noqa: BLE001
            tried.append(f"{kind}查询出错：{type(exc).__name__}")
            continue
        if not info:
            continue
        vals = {k: int(v or 0) for k, v in (info.get("vals") or {}).items()}
        total = int(info.get("total") or sum(vals.values()))
        lines = [f"【{kind}】{info.get('name')}　六项和 {total}"]
        parts = [f"{stat_cn.get(k, k)}+{v}" for k, v in vals.items() if v]
        if parts:
            lines.append("  " + "  ".join(parts))
        else:
            lines.append("  （没有逐项面板加成）")
        text = str(info.get("text") or info.get("desc") or "").strip()
        if text:
            lines.append("  原文：" + (text[:260] + ("…" if len(text) > 260 else "")))
        return "\n".join(lines)
    hint = "；".join(tried) if tried else ""
    return (
        f"套装 / 称号 / 目镜里都没找到「{t}」。"
        + (f"（{hint}）" if hint else "")
        + "　试试简称：圣芒 / 晨曦 / 裁决 / 神话 / 星光之旅 / 漫游者-AH"
    )


def format_equip_compare(
    kb: Any,
    *,
    suits: str = "",
    titles: str = "",
    eyes: str = "",
) -> str:
    """横向对比多件套装/称号/目镜，按六项和降序并标注最高项（含缺项防崩溃修复）。"""

    def _dw(x: str) -> int:
        return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in str(x))

    def _lpad(x: str, w: int) -> str:
        return str(x) + " " * max(0, w - _dw(x))

    def _rpad(x: str, w: int) -> str:
        return " " * max(0, w - _dw(x)) + str(x)

    stat_cn = getattr(kb, "_STAT_CN", {}) or {}
    keys = ["atk", "def", "sp_atk", "sp_def", "spd", "hp"]
    name_w = 16
    head = (
        "  "
        + _lpad("名称", name_w)
        + _rpad("六项和", 7)
        + "".join(_rpad(stat_cn.get(k, k), 5) for k in keys)
    )

    def _split(v: str) -> list[str]:
        return [x.strip() for x in str(v or "").replace("，", ",").split(",") if x.strip()]

    def _table(group: list[str], label: str, fn) -> list[str]:
        rows: list[tuple[str, int | None, dict[str, int]]] = []
        for name in group:
            try:
                info = fn(name) or {}
            except Exception:  # noqa: BLE001
                info = {}
            if not info:
                rows.append((name, None, {}))
                continue
            vals = {k: int((info.get("vals") or {}).get(k, 0) or 0) for k in keys}
            rows.append(
                (
                    str(info.get("name") or name),
                    int(info.get("total") or sum(vals.values())),
                    vals,
                )
            )
        rows.sort(key=lambda r: (r[1] is not None, r[1] or 0), reverse=True)
        best: dict[str, int] = {}
        for k in keys:
            vals_k = [
                r[2].get(k, 0) for r in rows if r[1] is not None and r[2].get(k, 0) > 0
            ]
            best[k] = max(vals_k) if vals_k else 0
        best_total = max((r[1] for r in rows if r[1] is not None), default=0)

        out = [f"【{label}】", head]
        multi = sum(1 for r in rows if r[1] is not None) > 1
        for nm, tot, vl in rows:
            if tot is None:
                out.append("  " + _lpad(nm, name_w) + _rpad("查不到", 12))
                continue
            line = (
                "  "
                + _lpad(nm, name_w)
                + _rpad(str(tot), 7)
                + "".join(_rpad(str(vl.get(k, 0)), 5) for k in keys)
            )
            mark = []
            if multi and tot == best_total:
                mark.append("六项和最高")
            win = [k for k in keys if vl.get(k, 0) and vl.get(k, 0) == best[k]]
            if multi and win and len(win) < len(keys):
                mark.append("最高：" + "、".join(stat_cn.get(k, k) for k in win))
            nz = sum(1 for k in keys if vl.get(k, 0))
            if nz < len(keys):
                mark.append(f"只加 {nz} 项")
            if mark:
                line += "  ← " + "；".join(mark)
            out.append(line)
        return out

    blocks = []
    for group, label, fn in (
        (_split(suits), "套装", kb.lookup_suit),
        (_split(titles), "称号", kb.lookup_title),
        (_split(eyes), "目镜", kb.lookup_eyepiece),
    ):
        if group:
            blocks.append("\n".join(_table(group, label, fn)))

    if not blocks:
        return (
            "给要对比的装备名，逗号分隔。例如：\n"
            '  suits="圣芒,裁决"\n'
            '  titles="星光之旅,神话"\n'
            '  eyes="漫游者-AH,漫游者-AS"'
        )
    return "\n\n\n".join(blocks)
