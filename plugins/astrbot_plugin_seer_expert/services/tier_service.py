# -*- coding: utf-8 -*-
"""夯拉榜输入解析服务（从 main.py _tier_parse 抽离）。"""
from __future__ import annotations

import re

TIER_BY_ORDINAL: dict[str, str] = {
    "1": "夯", "2": "顶级", "3": "人上人", "4": "NPC", "5": "拉完了",
    "①": "夯", "②": "顶级", "③": "人上人", "④": "NPC", "⑤": "拉完了",
    "一": "夯", "二": "顶级", "三": "人上人", "四": "NPC", "五": "拉完了",
}


def parse_tier_spec(spec: str) -> list[dict]:
    """解析分级榜的输入（支持显式分级与编号顺序两种写法）。"""
    text = str(spec or "").strip()
    if not text:
        return []

    num_pat = re.compile(
        r"(?:^|[\s;|；，,])"
        r"(?:(?P<arabi>[1-5１２３４５])\s*[.．、)\）：:]"
        r"|(?P<hans>[一二三四五])\s*[、.．,，])"
        r"\s*"
        r"|(?P<circ>[①②③④⑤])\s*"
    )
    marks = list(num_pat.finditer(text))
    if len(marks) >= 2:
        rows: list[dict] = []
        seen_tier: set[str] = set()
        for idx, m in enumerate(marks):
            ordinal = m.group("arabi") or m.group("circ") or m.group("hans") or ""
            ordinal = ordinal.translate(str.maketrans("１２３４５", "12345"))
            tier = TIER_BY_ORDINAL.get(ordinal)
            if tier is None:
                continue
            start = m.end()
            end = marks[idx + 1].start() if idx + 1 < len(marks) else len(text)
            body = text[start:end].strip().rstrip(";；|")
            pets = [p.strip() for p in re.split(r"[,，、/／\s]+", body) if p.strip()]
            pets = [p for p in pets if re.search(r"[\w\u4e00-\u9fff]", p)]
            if not pets:
                continue
            if tier in seen_tier:
                rows[[r["tier"] for r in rows].index(tier)]["pets"].extend(pets)
            else:
                rows.append({"tier": tier, "pets": pets})
                seen_tier.add(tier)
        if rows:
            return rows

    chunks = re.split(r"[\s;|；]+", text)
    rows = []
    for chunk in chunks:
        chunk = chunk.strip()
        if not chunk:
            continue
        m = re.match(r"^(.{1,6}?)[:：](.+)$", chunk)
        if not m:
            continue
        tier, rest = m.group(1).strip(), m.group(2).strip()
        pets = [p.strip() for p in re.split(r"[,，、/／]+", rest) if p.strip()]
        if pets:
            rows.append({"tier": tier, "pets": pets})
    return rows
