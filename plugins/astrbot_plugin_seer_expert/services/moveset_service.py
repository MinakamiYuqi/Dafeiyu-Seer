# -*- coding: utf-8 -*-
"""配招分析服务（从 main.py seer_moveset 抽离）。"""
from __future__ import annotations

import re
from typing import Any, Callable

try:
    from ..kb_core.build_index import (
        FUNC_PAT,
        _COND_WORDS,
        extract_skill_funcs as _extract_skill_funcs,
        has_uncond_cimian as _has_uncond_cimian,
    )
except ImportError:
    from kb_core.build_index import (  # type: ignore[no-redef]
        FUNC_PAT,
        _COND_WORDS,
        extract_skill_funcs as _extract_skill_funcs,
        has_uncond_cimian as _has_uncond_cimian,
    )


def _tag_skill(x: dict) -> str:
    """技能标签：先制/属性/威力/效果条数。"""
    bits = []
    if x.get("priority"):
        bits.append(f"先制{x['priority']:+d}")
    if not x.get("power"):
        bits.append("属性")
    if x.get("power"):
        bits.append(f"威{x['power']}")
    n_eff = len(x.get("effects") or [])
    bits.append(f"{n_eff}条" if n_eff else "白板")
    return x["name"] + (f"({'·'.join(bits)})" if bits else "")


def _skill_funcs(x: dict, precompiled: dict[int, set[str]] | None = None) -> set[str]:
    sid = x.get("id")
    if precompiled is not None and sid in precompiled:
        return set(precompiled[sid])
    return _extract_skill_funcs(x.get("effects") or ())


def _is_atk(x: dict) -> bool:
    return (x.get("category_id") or 0) in (1, 2)


def build_moveset_report(
    kb: Any,
    name: str,
    fallback_detail_fn: Callable[[str, Any, int], str],
) -> str:
    """构建精灵配招参考全文。"""
    pets = kb.find_pets(name)
    if not pets:
        return f"未收录精灵「{name}」。"
    pid, pname = pets[0]
    fixed = kb.get_moveset(pid)
    if fixed:
        detail = kb.get_moveset_detail(pid) or fallback_detail_fn(pname, fixed, pid)
        return detail + (
            "\n（玩家已定型：这里只确定「带哪几个技能」，"
            "**不代表摆放位次** —— 位次按玩法定（空元尤其如此，失力流/免控流摆法不同），"
            "别自己排；要调整先问玩家）"
        )

    g = kb.pet_skills_grouped(pid)
    # 一次性批量 O(1) 读取离线预编译的技能功能标签（未建索引时自动回落实时正则）
    _all_sids = [int(x["id"]) for v in g.values() for x in (v or []) if x.get("id")]
    _tag_fn = getattr(kb, "skill_tags_batch", None)
    _pre_tags: dict[int, set[str]] = _tag_fn(_all_sids) if callable(_tag_fn) and _all_sids else {}

    def _sf(x: dict) -> set[str]:
        return _skill_funcs(x, _pre_tags)

    core = []
    core += g.get("fifth_new") or []
    core += g.get("lv0") or []
    core += g.get("new_skills") or []

    slots: set[str] = set()
    core_atk = [x for x in core if _is_atk(x) and not x.get("fifth")]
    core_all_uniq = {x["id"]: x for x in core}
    for x in core_all_uniq.values():
        if x.get("fifth"):
            slots.add("第五")
        f = _sf(x)
        if "强化" in f:
            slots.add("强化")
        if f & {"免控", "弹控", "次免"}:
            slots.add("免控/弹控")
    if any((x.get("priority") or 0) >= 3 for x in core_atk):
        slots.add("先手")
    big_atk = [x for x in core_atk if (x.get("priority") or 0) < 3]
    if big_atk:
        best = max(big_atk, key=lambda x: (len(x.get("effects") or []), x.get("power") or 0))
        if len(best.get("effects") or []) >= 3:
            slots.add("大招")
    missing = [s for s in ("先手", "强化", "免控/弹控", "大招", "第五") if s not in slots]
    has_awaken = len(core_all_uniq) >= 3

    multi_skill = []
    for x in core_all_uniq.values():
        f = _sf(x)
        n = int("强化" in f) + int(bool(f & {"免控", "弹控", "次免"}))
        if n >= 2:
            multi_skill.append(x["name"])

    lines = [f"【{pname}】配招参考"]
    remain_slots = 5
    if has_awaken:
        lines.append(
            "【五格模板】"
            + "  ".join(
                ("✅" + s) if s not in missing else ("❌" + s)
                for s in ("先手", "强化", "免控/弹控", "大招", "第五")
            )
        )
        if missing:
            note = ""
            if "大招" in missing:
                note = "（该精灵没有 140+ 的非第五攻击技能时，第五兼大招位，不用硬补）"
            lines.append(f"【缺口】{'、'.join(missing)} → 优先从旧技能里补这几项{note}")
        else:
            lines.append("【缺口】无，五格已满，旧技能只按手感微调")
        if multi_skill:
            lines.append(
                f"⚠ {'、'.join(multi_skill)} 一个技能同时顶多格 —— "
                "别当成两个技能；五格看着满，实际技能位还有富余"
            )

        covered: set[str] = set()
        for x in core_all_uniq.values():
            covered |= _sf(x)
        gap_funcs = [f for f in ("回血", "吸血", "控制", "弱免") if f not in covered]
        if gap_funcs:
            own_sk = [x for v in g.values() for x in v if (x.get("owners") or 1) == 1]
            sugg = []
            for fn in gap_funcs:
                h = [
                    x
                    for x in own_sk
                    if fn in _sf(x)
                    and not x.get("fifth")
                    and x["id"] not in core_all_uniq
                ]
                h.sort(key=lambda x: -len(x.get("effects") or []))
                if h:
                    sugg.append(f"{fn}→{h[0]['name']}({len(h[0].get('effects') or [])}条)")
            if sugg:
                lines.append("【剩余技能位建议】按没被覆盖的功能挑（独占·词条多的优先）：" + "；".join(sugg))

        own_pool = [x for v in g.values() for x in v if (x.get("owners") or 1) == 1]
        pools = (list(core_all_uniq.values()), own_pool)

        def _first(pred):
            for pool in pools:
                c = sorted([x for x in pool if pred(x)], key=lambda x: -len(x.get("effects") or []))
                if c:
                    return c[0]
            return None

        chosen: dict[str, dict] = {}
        if g.get("fifth_new"):
            chosen["第五"] = g["fifth_new"][0]
        sp2 = _first(lambda x: (x.get("priority") or 0) >= 3 and _is_atk(x))
        if sp2:
            chosen["先手"] = sp2
        big2 = _first(
            lambda x: _is_atk(x)
            and not x.get("fifth")
            and (x.get("priority") or 0) < 3
            and len(x.get("effects") or []) >= 3
        )
        if big2:
            chosen["大招"] = big2
        qh2 = (
            _first(lambda x: "强化" in _sf(x) and (x.get("category_id") or 0) == 4)
            or _first(lambda x: "强化" in _sf(x))
        )
        if qh2:
            chosen["强化"] = qh2
        mk2 = (
            _first(lambda x: bool({"免控", "弹控", "次免"} & _sf(x)) and (x.get("category_id") or 0) == 4)
            or _first(lambda x: bool({"免控", "弹控", "次免"} & _sf(x)))
        )
        if mk2:
            chosen["免控"] = mk2

        fifth_pw = (g["fifth_new"][0].get("power") or 0) if g.get("fifth_new") else 0
        parts = []
        for s in ("先手", "强化", "免控", "大招", "第五"):
            x = chosen.get(s)
            if x:
                parts.append(f"{s}={x['name']}")
            elif s == "大招" and fifth_pw >= 140:
                parts.append("大招=第五兼（威%d）" % fifth_pw)
            else:
                parts.append(f"{s}=缺")
        in_use = len({id(x) for x in chosen.values()})
        remain_slots = max(0, 5 - in_use)
        lines.append("【推荐五格】" + " / ".join(parts))
        miss_real = [s for s in ("先手", "强化", "免控") if s not in chosen]
        if miss_real:
            gap_pick = []
            for s2 in miss_real:
                if s2 == "强化":
                    pred2 = lambda x: "强化" in _sf(x)
                elif s2 == "免控":
                    pred2 = lambda x: bool({"免控", "弹控", "次免"} & _sf(x))
                else:
                    pred2 = lambda x: (x.get("priority") or 0) >= 3 and _is_atk(x)
                c2 = [x for x in own_pool if pred2(x) and (x.get("category_id") or 0) == 4]
                if not c2:
                    c2 = [x for x in own_pool if pred2(x) and not x.get("fifth")]
                c2.sort(key=lambda x: -len(x.get("effects") or []))
                if c2:
                    gap_pick.append(f"{s2}→{c2[0]['name']}({len(c2[0].get('effects') or [])}条)")
            lines.append(
                f"（真缺：{'、'.join(miss_real)}"
                + (f" —— 候选：{'；'.join(gap_pick)}" if gap_pick else " —— 库里没有可补的")
                + f"；已用 {in_use} 个技能位）"
            )
        else:
            lines.append(
                f"（已用 {in_use} 个技能位，游戏共 5 格"
                + (f"，剩 {5 - in_use} 位按上面建议补）" if in_use < 5 else "）")
            )

        conv = []
        try:
            for e in kb.pet_effects(pid) or []:
                txt = e.get("desc") or ""
                m = re.search(r"第五技能转化为([^；;。|]+)", txt)
                if m:
                    conv.append((e.get("name") or "", m.group(1).strip()))
        except Exception:
            conv = []
        if conv:
            lines.append("【第五转化】这只的第五战斗中会变，带哪条都一样：")
            for cn, ct in conv:
                lines.append(f"  · 获得「{cn}」→ 第五转化为 {ct}")

    all_own = [x for v in g.values() for x in v if (x.get("owners") or 1) == 1]
    all_shared = [x for v in g.values() for x in v if (x.get("owners") or 1) > 1]
    core_list = (g.get("fifth_new") or []) + (g.get("lv0") or []) + (g.get("new_skills") or [])
    core_ids = {y["id"] for y in core_list}
    leg_hi = [
        x
        for x in all_own
        if len(x.get("effects") or []) >= 3 and not x.get("priority") and x["id"] not in core_ids
    ]

    def _pick(pred, limit=3):
        for pool in (core_list, leg_hi, all_shared):
            hits = sorted([x for x in pool if pred(x)], key=lambda x: -len(x.get("effects") or []))
            if hits:
                return hits[:limit]
        return []

    alias_lines = []
    p150 = sorted([x for x in all_own if (x.get("power") or 0) == 150], key=lambda x: -len(x.get("effects") or []))
    if p150:
        alias_lines.append("  150 → " + " / ".join(f"{x['name']}({len(x.get('effects') or [])}条)" for x in p150[:3]))
    sp3 = sorted(
        [x for x in all_own if (x.get("priority") or 0) >= 3],
        key=lambda x: (-(x.get("priority") or 0), -(x.get("power") or 0)),
    )
    if sp3:
        alias_lines.append("  先手 → " + " / ".join(f"{x['name']}(先制{x['priority']:+d})" for x in sp3[:3]))
    qh = _pick(lambda x: "强化" in _sf(x) and (x.get("category_id") or 0) == 4) or _pick(
        lambda x: "强化" in _sf(x)
    )
    alias_lines.append("  强化 → " + (" / ".join(x["name"] for x in qh) if qh else "（技能里没有；看魂印或旧技能）"))
    mk = _pick(
        lambda x: bool({"免控", "弹控", "次免"} & _sf(x)) and (x.get("category_id") or 0) == 4
    ) or _pick(lambda x: bool({"免控", "弹控", "次免"} & _sf(x)))
    alias_lines.append(
        "  免控 → " + (" / ".join(x["name"] for x in mk) if mk else "（技能里没有，但**魂印可能有**，别直接说这只没免控）")
    )
    dual = {x["name"] for x in qh} & {x["name"] for x in mk}
    if dual:
        alias_lines.append(
            f"  ⚠ {'、'.join(sorted(dual))} 一个技能同时顶「强化+免控」两格 —— "
            "别当成两个技能，五格模板看着满了，实际还会空出一格"
        )
    if alias_lines:
        lines.append("【代称对照】（按这只精灵对号；已排除系列共用与白板技能）")
        lines.extend(alias_lines)

    if g.get("lv0"):
        lines.append(
            "★ Lv0·道具开启（不用练级，优先看这组——觉醒给的新技能基本都在这里）："
            + "、".join(_tag_skill(x) for x in g["lv0"])
        )
        if len(g["lv0"]) > 1:
            lv0_hint = f"  ↳ 这 {len(g['lv0'])} 个是**可选补位**，不必全带"
            if remain_slots > 0:
                lv0_hint += f"（五格之外还剩 {remain_slots} 位 → {len(g['lv0'])} 选 {remain_slots}）"
            else:
                lv0_hint += "（五格已占满，这组是备选/替换用）"
            lv0_hint += "。「新技能优先」= 同一功能新旧二选一带新的，不是全塞"
            lines.append(lv0_hint)

    sp = sorted(
        [x for v in g.values() for x in v if x.get("priority")],
        key=lambda x: (-x["priority"], -(x.get("power") or 0)),
    )
    if sp:
        lines.append("★ 先制技能（按先制度排序，先手优先看这里）：" + "、".join(_tag_skill(x) for x in sp))
    if g["fifth_new"]:
        lines.append(f"第五（一般带这条）：{_tag_skill(g['fifth_new'][0])}")
    if g["fifth_old"]:
        lines.append("旧第五（可替换，但通常不用）：" + "、".join(_tag_skill(f) for f in g["fifth_old"]))
    if g["new_skills"]:
        lines.append("本次新增技能：" + "、".join(_tag_skill(x) for x in g["new_skills"]))

    if g["legacy"]:
        legacy_all = g["legacy"]
        legacy_shared = [x for x in legacy_all if (x.get("owners") or 1) > 1]
        legacy_hi = [
            x
            for x in legacy_all
            if (x.get("owners") or 1) == 1
            and len(x.get("effects") or []) >= 3
            and not x.get("priority")
        ]
        if legacy_hi:
            def fills_score(x):
                f = _sf(x)
                s = 0
                if "免控/弹控" in missing and ("免控" in f or "弹控" in f):
                    s += 1
                if "强化" in missing and "强化" in f:
                    s += 1
                return s

            def fills(x):
                f = _sf(x)
                got = []
                if "免控" in missing and "免控" in f:
                    got.append("免控")
                if "免控/弹控" in missing and ("免控" in f or "弹控" in f):
                    got.append("免控/弹控")
                if "强化" in missing and "强化" in f:
                    got.append("强化")
                return got

            legacy_hi.sort(
                key=lambda x: (
                    -len(x.get("effects") or []),
                    -fills_score(x) if has_awaken else 0,
                    -(x.get("power") or 0),
                )
            )
            parts_leg = []
            for x in legacy_hi[:8]:
                fi = fills(x)
                parts_leg.append(_tag_skill(x) + (f"→补{'+'.join(fi)}" if fi and has_awaken else ""))
            lines.append("其余可选（独占·按词条数排序；带「→补」的是能填缺口的）：" + "、".join(parts_leg))
        if legacy_shared:
            shared_names = "、".join(x["name"] for x in legacy_shared[:10])
            lines.append(f"（已排除 {len(legacy_shared)} 个系列共用技能，如 {shared_names}）")

    lines.append("提醒：第五只能带一个；新技能优先；威力不是唯一标准，控制/续航/先制按场合配。")
    lines.append("★ 跟觉醒新技能效果类型重复的旧技能不要带（强化/免控/弹控/吸血这类同一功能只留一个）。")
    lines.append("要看某条技能的完整效果，用 seer_skill 查它（很多技能 info 字段为空，效果在 effects 里）。")
    return "\n".join(lines)
