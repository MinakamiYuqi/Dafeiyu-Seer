# -*- coding: utf-8 -*-
"""伤害计算与区间推演服务（从 main.py seer_damage 抽离）。"""
from __future__ import annotations

import re
from typing import Any


def parse_span_spec(spec: str, *, lo: int = 1, hi: int = 400, cap: int = 120) -> list[int] | None:
    """把 '20~60' 解析成 [20..60]；单值/空/超限返回 None（表示不枚举）。"""
    t = str(spec or "").strip()
    if not t:
        return None
    m = re.fullmatch(r"(\d+)\s*[~\-－—]\s*(\d+)", t)
    if not m:
        return None
    a, b = int(m.group(1)), int(m.group(2))
    if a > b:
        a, b = b, a
    a, b = max(lo, a), min(hi, b)
    n = b - a + 1
    if n <= 1 or n > cap:
        return None
    return list(range(a, b + 1))


def format_damage_report(
    kb: Any,
    *,
    power: int = 0,
    atk: int = 0,
    defense: int = 0,
    level: int = 100,
    attack_type: str = "",
    defend_type: str = "",
    type_mult: float = 0.0,
    type_mult_cap: float = 0.0,
    stab: float = 1.5,
    crit: float = 1.0,
    other: float = 1.0,
    random: str = "range",
    power_boost: float = 0.0,
    power_flat: float = 0.0,
    variable_power: bool = False,
    general_add: float = 0.0,
    extra_add: str = "",
    general_reduce: float = 0.0,
    extra_reduce: str = "",
    resist: str = "full",
    flat: str = "",
    percent: str = "",
    true_damage: float = 0.0,
    attr_damage: float = 0.0,
    attr_type: str = "",
    atk_stage: int = 0,
    defense_stage: int = 0,
    power_span: str = "",
    hits: str = "1",
    target_hp: float = 0.0,
) -> str:
    """计算单值或区间期望伤害并格式化为文本。"""
    h_list = parse_span_spec(hits, lo=1, hi=300, cap=120)
    p_list = parse_span_spec(power_span, lo=1, hi=2000, cap=400)
    if h_list or p_list:
        p_vals = p_list or [int(power or 0)]
        h_vals = h_list or [max(1, int(str(hits).strip() or 1))]
        if not any(p_vals):
            return "区间模式要给 power（单值）或 power_span（区间），现在两个都空。"
        vals: list[int] = []
        first = None
        for p in p_vals:
            for h in h_vals:
                for fl in range(217, 256):
                    v2 = kb.dmg_view(
                        power=p, atk=atk, defense=defense, level=level,
                        attack_type=attack_type, defend_type=defend_type,
                        type_mult=type_mult, type_mult_cap=type_mult_cap,
                        stab=stab, crit=crit, other=other, random=fl,
                        power_boost=power_boost, power_flat=power_flat,
                        variable_power=variable_power,
                        general_add=general_add, extra_add=extra_add,
                        general_reduce=general_reduce, extra_reduce=extra_reduce,
                        resist=resist, flat=flat, percent=percent,
                        true_damage=true_damage, attr_damage=attr_damage,
                        attr_type=attr_type, atk_stage=atk_stage,
                        defense_stage=defense_stage, hits=h, target_hp=target_hp,
                    )
                    if not v2.get("ok"):
                        return v2.get("empty_hint") or "计算失败。"
                    if first is None:
                        first = v2
                    vals.append(int(v2["result"]["total"]))
        vals.sort()
        n = len(vals)
        r = first["result"]
        sc_lo = r.get("single_channel")
        sc_hi = r.get("single_channel_max")
        if sc_lo is None:
            seg_txt = ""
        elif sc_hi and sc_hi != sc_lo:
            seg_txt = f"；单段 {sc_lo}~{sc_hi}"
        else:
            seg_txt = f"；单段 {sc_lo}"
        pw_txt = f"威力 {p_vals[0]}" if len(p_vals) == 1 else f"威力 {p_vals[0]}~{p_vals[-1]}（{len(p_vals)} 档）"
        ht_txt = f"连击 {h_vals[0]}" if len(h_vals) == 1 else f"连击 {h_vals[0]}~{h_vals[-1]}（{len(h_vals)} 档）"
        return "\n".join([
            f"【区间推演】{pw_txt}｜{ht_txt}｜浮动 39 档",
            f"期望 {sum(vals) / n:.0f} ｜ 中位 {vals[n // 2]}",
            f"八成落 {vals[n // 10]}~{vals[n * 9 // 10]} ｜ 范围 {vals[0]}~{vals[-1]}",
            f"（枚举 {n} 种取值{seg_txt}，口径同 seer_damage）",
        ])

    try:
        hits_i = max(1, int(str(hits).strip() or 1))
    except (TypeError, ValueError):
        return f"hits 认不出：{hits!r}（写整数如 \"1\"，或区间如 \"20~60\"）"

    v = kb.dmg_view(
        power=power, atk=atk, defense=defense, level=level,
        attack_type=attack_type, defend_type=defend_type, type_mult=type_mult,
        type_mult_cap=type_mult_cap,
        stab=stab, crit=crit, other=other, random=random,
        power_boost=power_boost, power_flat=power_flat,
        variable_power=variable_power,
        general_add=general_add, extra_add=extra_add,
        general_reduce=general_reduce, extra_reduce=extra_reduce,
        resist=resist, flat=flat, percent=percent,
        true_damage=true_damage, attr_damage=attr_damage, attr_type=attr_type,
        atk_stage=atk_stage, defense_stage=defense_stage,
        hits=hits_i, target_hp=target_hp,
    )
    if not v["ok"]:
        return v.get("empty_hint") or "计算失败。"

    r = v["result"]
    inp = v["inputs"]
    lines = [
        "【伤害计算】威力{p}｜攻{a}｜防{d}｜克制×{t}｜本系{s}｜连击{h}段".format(
            p=inp["power"], a=inp["atk"], d=inp["defense"],
            t=inp["type_mult"], s="1.5" if inp["stab"] == 1.5 else "1.0", h=inp["hits"],
        )
    ]
    if inp.get("power_real") and inp["power_real"] != inp["power"]:
        lines.append(f"威力加成后：{inp['power']} → {inp['power_real']:.0f}")
    if inp.get("atk_real") != inp["atk"] or inp.get("def_real") != inp["defense"]:
        lines.append(
            f"等级修正：攻 {inp['atk']}→{inp['atk_real']:.0f}｜防 {inp['defense']}→{inp['def_real']:.0f}"
        )
    if v.get("slot_hints"):
        lines.append("〔乘区〕\n" + "\n".join(f"- {h}" for h in v["slot_hints"]))
    if v.get("float_hint"):
        lines.append("〔浮动〕" + v["float_hint"])

    for key, label in (
        ("attack_channel", "红伤"),
        ("flat_channel", "固伤"),
        ("percent_channel", "百分比"),
        ("attr_channel", "属性伤害"),
        ("true_channel", "真伤"),
    ):
        val = r.get(key)
        if val:
            mn = r.get(key + "_min")
            lines.append(f"{label}：{val}" if mn is None else f"{label}：{mn}~{val}")
    if r.get("total") is not None:
        tmin = r.get("total_min")
        if tmin is not None and tmin != r["total"]:
            lines.append(
                f"合计：{tmin}~{r['total']}"
                f"（浮动 {r.get('float_range_pct') or ''}）".replace("（浮动 ）", "")
            )
        else:
            lines.append(f"合计：{r['total']}")
    if inp.get("target_hp") and r.get("total"):
        tmin2 = r.get("total_min")
        if tmin2 is not None and tmin2 != r["total"]:
            lines.append(f"占目标体力：{tmin2 / inp['target_hp']:.1%}~{r['total'] / inp['target_hp']:.1%}")
        else:
            lines.append(f"占目标体力：{r['total'] / inp['target_hp']:.1%}")
    if r.get("total_reduce"):
        lines.append(f"总减伤：{r['total_reduce']:.0%}")

    lines.append("（口径：通用增伤相加、额外增伤连乘；总减伤=1-(1-通用)×(1-额外)；魂印/特性请折算成参数）")
    return "\n".join(lines)
