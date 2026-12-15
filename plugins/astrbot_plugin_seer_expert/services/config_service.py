# -*- coding: utf-8 -*-
"""配置图参数求解、校验、增量修改与回执格式化服务（从 main.py 抽离）。"""
from __future__ import annotations

import logging
import json
import os
import re
from pathlib import Path
from typing import Any

try:
    from .. import seer_paths
except ImportError:
    import seer_paths  # type: ignore[no-redef]

logger = logging.getLogger("astrbot_plugin_seer_expert.config_service")

STAT_ALIAS: dict[str, str] = {
    "攻": "atk",
    "防": "def",
    "特攻": "sp_atk",
    "特防": "sp_def",
    "速": "spd",
    "体": "hp",
}


def solve_ev_targets(
    kb: Any,
    name: str,
    spec: str,
    *,
    nature: str = "",
    mints: list[str] | None = None,
    suit: str = "",
    title: str = "",
    eye: str = "",
    team_skip: str = "",
    talent: int = 31,
    hpup: int = 20,
) -> dict[str, Any]:
    """把「atk=max, sp_def=430, hp=1040, rest=spd」反推成学习力字符串。

    硬约束：单项 <= 252（或末位极限），总和 <= 510；不可达时不硬凑并明确提示。
    """
    ev_item_cap = 252
    ev_total_cap = 510

    fixed: dict[str, int] = {}
    max_keys: set[str] = set()
    want: list[tuple[str, int]] = []
    rest_key = ""

    for piece in re.split(r"[,，;；\s]+", str(spec or "")):
        piece = piece.strip()
        if not piece or "=" not in piece:
            continue
        k, _, v = piece.partition("=")
        k = STAT_ALIAS.get(k.strip(), k.strip())
        v = v.strip()
        if k in ("rest", "剩", "剩下"):
            rest_key = STAT_ALIAS.get(v, v)
            continue
        if v.lower() in ("max", "满", "拉满"):
            fixed[k] = 252
            max_keys.add(k)
        elif v.isdigit():
            n = int(v)
            if n <= 255:
                fixed[k] = n
            else:
                want.append((k, n))
    if not fixed and not want and not rest_key:
        return {}

    def _render(m: dict[str, int]) -> str:
        return ",".join(f"{a}={b}" for a, b in m.items())

    def _probe(m: dict[str, int]) -> dict[str, int]:
        v = kb.config_view(
            name,
            talent=talent,
            nature=nature or "",
            ev=_render(m),
            mints=list(mints or []),
            suit=suit,
            title=title,
            eye=eye,
            team_skip=team_skip,
            hpup=hpup,
        )
        if not v.get("found"):
            return {}
        return {b["key"]: b["value"] for b in v["battle"]}

    if fixed:
        try:
            hits = kb.find_pets(name)
            st = kb.pet_stats(hits[0][0]) if hits else {}
            for k in list(max_keys):
                v_cur = fixed.get(k, 0)
                if v_cur >= 252:
                    base_val = int((st or {}).get(k) or 0)
                    if base_val:
                        lim = kb.ev_limit(base_val)
                        if lim:
                            if base_val % 10 in (0, 5):
                                others = sum(v2 for k2, v2 in fixed.items() if k2 != k)
                                if others + 254 <= ev_total_cap:
                                    lim = max(int(lim), 254)
                            fixed[k] = lim
                    else:
                        fixed[k] = 254
        except Exception as e:
            logger.debug("[seer_expert] ev_table 查表失败，退回 252：%s", e)

    base = dict(fixed)
    notes: list[str] = []
    unreachable: list[str] = []

    if sum(base.values()) > ev_total_cap:
        return {"error": f"光是刷满的项就已经 {sum(base.values())} 点，超过上限 510。"}

    for kk, target in want:
        budget_left = ev_total_cap - sum(base.values())
        if budget_left <= 0:
            unreachable.append(f"{kk} 目标{target}（预算已用完）")
            continue
        cap = min(ev_item_cap, (budget_left // 4) * 4)
        best: tuple[int | None, int | None, int | None] = (None, None, None)

        def _try_ev(ev_try: int, cur_best):
            trial = dict(base)
            trial[kk] = ev_try
            got = _probe(trial)
            if not got:
                return cur_best, True
            gap = abs(got.get(kk, 0) - target)
            if cur_best[2] is None or gap < cur_best[2]:
                cur_best = (ev_try, got.get(kk, 0), gap)
            return cur_best, gap == 0

        stop = False
        for ev_try in range(0, cap + 1, 4):
            best, stop = _try_ev(ev_try, best)
            if stop:
                break
        if not stop and best[0] is not None:
            lo = max(0, best[0] - 4)
            hi = min(cap, best[0] + 4)
            for ev_try in range(lo, hi + 1):
                if ev_try % 4 == 0:
                    continue
                best, stop = _try_ev(ev_try, best)
                if stop:
                    break

        if best[0] is None:
            unreachable.append(f"{kk} 目标{target}（算不出）")
            continue

        ev_used, actual, gap = best
        base[kk] = ev_used
        if gap == 0:
            notes.append(f"{kk} {target}→ev{ev_used}")
        elif ev_used >= cap:
            unreachable.append(
                f"{kk} 最多到 {actual}（差 {target - actual} 点；该配置下刷 {ev_used} 已是极限）"
            )
        else:
            notes.append(f"{kk} 目标{target}→ev{ev_used}（实际{actual}，差{gap}）")

    if rest_key:
        used = sum(base.values())
        left = max(0, ev_total_cap - used)
        left = min((left // 4) * 4, ev_item_cap)
        if left > 0:
            base[rest_key] = left
            notes.append(f"{rest_key} 剩余{left}")

    total = sum(base.values())
    if total > ev_total_cap:
        return {"error": f"学习力总和 {total} 超过上限 510。"}
    eff_total = sum(min(v, 252) for v in base.values())
    if eff_total > ev_total_cap:
        return {"error": f"有效学习力 {eff_total} 超过上限 510。"}

    out: dict[str, Any] = {"ev": _render(base), "note": "；".join(notes)}
    if unreachable:
        out["note"] = (out["note"] + "；" if out["note"] else "") + "⚠ 达不到：" + "；".join(unreachable)
        out["unreachable"] = unreachable
    return out


def prepare_config_card(
    kb: Any,
    *,
    name: str,
    preset: str = "",
    nature: str = "",
    ev: str = "",
    mints: str = "",
    gems: str = "",
    suit: str = "",
    title: str = "",
    eye: str = "",
    team_skip: str = "",
    soulmod: str = "",
    talent: int = 31,
    hpup: int = 20,
) -> dict[str, Any]:
    """解析并校验 seer_config_card 参数，计算 view 与缓存快照。

    返回 {"ok": False, "error": str} 或
    {"ok": True, "view": dict, "cache": dict, "own": dict, "inferred": list, "ev": str, "team_skip": str}。
    """
    is_generic_call = not any(
        str(x or "").strip()
        for x in (preset, nature, ev, mints, gems, suit, title, eye, team_skip, soulmod)
    )
    mint_list = [x.strip() for x in str(mints or "").replace("，", ",").split(",") if x.strip()]
    gem_list = [x.strip() for x in str(gems or "").replace("，", ",").split(",")]

    raw_ev = str(ev or "").strip()
    is_target_spec = False
    if raw_ev:
        flat = raw_ev.replace(" ", "")
        if "rest=" in flat or any(w in flat.lower() for w in ("max", "满", "拉满")):
            is_target_spec = True
        else:
            for n in re.findall(r"=(\d+)", flat):
                if int(n) > 255:
                    is_target_spec = True
                    break
    if is_target_spec:
        res = solve_ev_targets(
            kb,
            name,
            raw_ev,
            nature=nature,
            mints=mint_list,
            suit=suit,
            title=title,
            eye=eye,
            team_skip=team_skip,
            talent=talent,
            hpup=hpup,
        )
        if res.get("ev"):
            ev = res["ev"]
            if res.get("note"):
                logger.info("[seer_expert] ev 目标值反推：%s", res["note"])
        if res.get("error"):
            return {"ok": False, "error": res["error"]}

    if raw_ev and not is_target_spec:
        try:
            hits = kb.find_pets(name, limit=1)
            st0 = kb.pet_stats(hits[0][0]) if hits else {}
            pairs = re.findall(r"([a-zA-Z_]+)=(\d+)", raw_ev.replace(" ", ""))
            cur_ev: dict[str, int] = {}
            for k0, v0 in pairs:
                kk = STAT_ALIAS.get(k0, k0)
                if kk in st0 or kk in ("atk", "def", "sp_atk", "sp_def", "spd", "hp"):
                    cur_ev[kk] = int(v0)
            if cur_ev and st0:
                total = sum(cur_ev.values())
                bump_notes: list[str] = []
                for k1 in list(cur_ev):
                    if cur_ev[k1] < 252:
                        continue
                    b1 = int(st0.get(k1) or 0)
                    if not b1:
                        continue
                    lim1 = kb.ev_limit(b1) or 0
                    if b1 % 10 in (0, 5) and total - cur_ev[k1] + 254 <= 510:
                        lim1 = max(int(lim1), 254)
                    if lim1 <= cur_ev[k1]:
                        continue
                    add = lim1 - cur_ev[k1]
                    if total + add > 510:
                        add = 510 - total
                        lim1 = cur_ev[k1] + add
                    if add <= 0:
                        continue
                    cur_ev[k1] = lim1
                    total += add
                    bump_notes.append(f"{k1} {lim1 - add}→{lim1}（种族{b1}末位{b1 % 10}极限{lim1}）")
                if bump_notes:
                    ev = ",".join(f"{a}={b}" for a, b in cur_ev.items())
                    logger.info("[seer_expert] ev 自动补满：%s", "；".join(bump_notes))
        except Exception as e1:
            logger.debug("[seer_expert] ev 自动补满跳过：%s", e1)

    inferred: list[dict] = []
    if mint_list:
        ev_for_fill = str(ev or "")
        if not ev_for_fill.strip() and not any("·" in str(m or "") for m in mint_list):
            try:
                hits = kb.find_pets(name, limit=1)
                if hits:
                    st = kb.pet_stats(hits[0][0]) or {}
                    atk_v = int(st.get("atk") or 0)
                    spa_v = int(st.get("sp_atk") or 0)
                    if atk_v or spa_v:
                        ev_for_fill = "atk=254" if atk_v >= spa_v else "sp_atk=254"
                        logger.info(
                            "[seer_expert] 系列补全方向按种族推：%s（攻%d/特攻%d）",
                            ev_for_fill,
                            atk_v,
                            spa_v,
                        )
            except Exception:
                pass
        fill = kb.complete_mint_series(mint_list, ev_for_fill, name)
        if fill.get("inferred"):
            mint_list = fill["mints"]
            inferred = fill["inferred"]
            logger.info(
                "[seer_expert] 系列名补全：%s",
                "；".join(f"{x['series']}→{x['picked']}({x['reason']})" for x in inferred),
            )

    chk = kb.check_mints(mint_list)
    if chk["bad"]:
        msg = "刻印名对不上，先确认再出图：\n" + "\n".join(
            f"- {h}" for h in (chk["hints"] or [f"「{b}」查不到" for b in chk["bad"]])
        )
        msg += "\n（用 seer_mint 可以看这只精灵该装哪三个）"
        return {"ok": False, "error": msg}
    if mint_list and len(chk["ok"]) < len(mint_list):
        return {"ok": False, "error": "刻印数量对不上，重新确认一下要装哪三个。"}

    if mint_list:
        series_cnt: dict[str, int] = {}
        for m in mint_list:
            try:
                cls = kb.mint_class(m)
            except Exception:
                cls = ""
            if cls:
                series_cnt[cls] = series_cnt.get(cls, 0) + 1
        over = [f"{k}×{v}" for k, v in series_cnt.items() if v > 2]
        if over:
            return {
                "ok": False,
                "error": (
                    f"同系列最多装 2 个，你现在是 {'、'.join(over)}。\n"
                    "换掉一个（或者告诉我换成哪个系列）再出图。"
                ),
            }

    if not team_skip:
        auto_skip = kb.suggest_team_skip(name, nature, ev)
        if auto_skip:
            team_skip = auto_skip
            logger.info("[seer_expert] 战队自动跳过：%s（%s）", auto_skip, name)

    if not str(soulmod or "").strip():
        auto_sm = kb.detect_soulmod(name)
        if auto_sm.get("average"):
            soulmod = "均分"
        elif auto_sm.get("pct"):
            soulmod = f"体力{int(auto_sm['pct'] * 100)}"
        elif auto_sm.get("atk_diff_flag"):
            soulmod = "双攻差5"
            logger.info("[seer_expert] 英雄之耀按满 5 层计（%s）", name)
        if soulmod:
            logger.info("[seer_expert] 魂印派生自动识别：%s（%s）", soulmod, auto_sm.get("reason"))

    preset_use = str(preset or "").strip() or "爆体"
    own = kb.pet_build(name) or {}
    b = kb.build_view(
        name, preset_use, nature=nature, ev=ev, suit=suit, title=title, eye=eye, talent=talent
    )
    if b.get("found"):
        if not str(nature or "").strip():
            picked = kb.pick_nature_by_ev(
                b.get("pid") or 0, str(ev or ""), fallback=b.get("nature") or ""
            )
            if picked.get("nature"):
                nature = picked["nature"]
                logger.info("[seer_expert] 性格按学习力侧重：%s", picked.get("reason") or "")
            else:
                nature = b.get("nature") or ""
        if not str(ev or "").strip():
            if b.get("ev_raw"):
                ev = b["ev_raw"]
            else:
                plan = b.get("ev_plan") or {}
                if plan:
                    ev = ",".join(f"{k}={v}" for k, v in plan.items())
        if not mint_list:
            mint_list = [x for x in (b.get("mints") or []) if x]
        if not str(team_skip or "").strip():
            team_skip = b.get("team_skip") or ""
        if not suit:
            suit = b.get("suit") or ""
        if not title:
            title = b.get("title") or ""
        if not eye:
            eye = b.get("eye") or ""
    elif preset:
        return {"ok": False, "error": b.get("empty_hint") or f"配装失败：{name}"}

    sm_auto = kb.resolve_soulmod(name, soulmod if str(soulmod or "").strip() else None)
    sm_pct = float(sm_auto.get("soulmod_pct") or 0.0)
    sm_diff = int(sm_auto.get("soulmod_atk_diff") or 0)
    sm_avg = bool(sm_auto.get("soulmod_average"))
    sm_ddef = float(sm_auto.get("soulmod_double_def_pct") or 0.0)
    if sm_auto.get("src"):
        logger.info("[seer_expert] 魂印派生：%s", sm_auto["src"])

    def _default_eq(val: str, fallback: str) -> str:
        s = str(val or "").strip()
        if s in ("无", "0", "none", "None", "-"):
            return ""
        return s or fallback

    suit = _default_eq(suit, "晨曦")
    title = _default_eq(title, "神话")
    eye = _default_eq(eye, "漫游者-AH")

    view = kb.config_view(
        name,
        talent=talent,
        nature=nature or "",
        ev=ev or 0,
        mints=mint_list,
        gems=gem_list,
        suit=suit,
        title=title,
        eye=eye,
        team_skip=team_skip,
        hpup=hpup,
        soulmod_pct=sm_pct,
        soulmod_atk_diff=sm_diff,
        soulmod_average=sm_avg,
        soulmod_double_def_pct=sm_ddef,
        soulmod="",
    )
    if not view.get("found"):
        return {"ok": False, "error": view.get("empty_hint") or f"找不到精灵：{name}"}

    cache = {
        "name": name,
        "talent": talent,
        "nature": nature or "",
        "ev": ev or "",
        "mints": list(mint_list),
        "gems": list(gem_list),
        "suit": suit,
        "title": title,
        "eye": eye,
        "team_skip": team_skip,
        "hpup": hpup,
        "soulmod_pct": sm_pct,
        "soulmod_atk_diff": sm_diff,
        "soulmod_average": sm_avg,
        "soulmod_double_def_pct": sm_ddef,
    }
    pet_id = int((view.get("pet") or {}).get("id") or 0)
    player_uploads = find_player_config_uploads(
        pet_id, seerapi_path=getattr(kb, "seer_path", None)
    ) if pet_id else []
    return {
        "ok": True,
        "view": view,
        "cache": cache,
        "own": own,
        "inferred": inferred,
        "ev": ev,
        "team_skip": team_skip,
        "is_generic_call": is_generic_call,
        "player_uploads": player_uploads,
    }


_CONFIG_IMG_SUFFIXES = (".png", ".webp", ".jpg", ".jpeg")


def find_player_config_uploads(
    pet_id: int,
    configs_root: str | Path | None = None,
    seerapi_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    """只读扫描 seer_info 的 pet_configs/<pet_id>/ 群友投稿列表（零跨插件依赖）。"""
    if not pet_id:
        return []
    root_str = str(configs_root) if configs_root else seer_paths.find_pet_configs_dir(seerapi_path)
    if not root_str:
        return []
    root = Path(root_str)
    if not root.is_dir():
        return []

    out: list[dict[str, Any]] = []
    sub = root / str(int(pet_id))
    if sub.is_dir():
        # 按数字索引 1, 2, 3... 排序
        by_idx: dict[int, Path] = {}
        for p in sub.iterdir():
            if not p.is_file() or p.suffix.lower() not in _CONFIG_IMG_SUFFIXES:
                continue
            if p.stem.isdigit():
                by_idx.setdefault(int(p.stem), p)
        for idx in sorted(by_idx):
            img = by_idx[idx]
            author, note = "", ""
            meta_p = sub / f"{idx}.json"
            if meta_p.is_file():
                try:
                    meta = json.loads(meta_p.read_text(encoding="utf-8"))
                    author = str(meta.get("author") or "").strip()
                    note = str(meta.get("note") or "").strip()
                except Exception:
                    pass
            out.append({"index": idx, "path": str(img), "author": author, "note": note})
    else:
        # 兼容旧单图布局 <root>/<pet_id>.png
        for suf in _CONFIG_IMG_SUFFIXES:
            img = root / f"{int(pet_id)}{suf}"
            if img.is_file():
                author, note = "", ""
                meta_p = root / f"{int(pet_id)}.json"
                if meta_p.is_file():
                    try:
                        meta = json.loads(meta_p.read_text(encoding="utf-8"))
                        author = str(meta.get("author") or "").strip()
                        note = str(meta.get("note") or "").strip()
                    except Exception:
                        pass
                out.append({"index": 1, "path": str(img), "author": author, "note": note})
                break
    return out


def format_config_card_reply(prep: dict[str, Any], sent: bool) -> str:
    """组装 seer_config_card 文字回执。"""
    view = prep["view"]
    own = prep.get("own") or {}
    inferred = prep.get("inferred") or []
    team_skip = prep.get("team_skip") or ""
    ev = prep.get("ev") or ""
    uploads = prep.get("player_uploads") or []

    six = " / ".join(f"{b['cn']}{b['value']}" for b in (view.get("battle") or []))
    auto = [f"战队跳{team_skip}"] if team_skip else []
    note = ("（自动：" + "、".join(auto) + "）") if auto else ""
    sm_lines = [
        str(n).replace("__CONT__", "") for n in (view.get("notes") or []) if "魂印" in str(n)
    ]
    if sm_lines:
        note = (note[:-1] + "；" if note else "（") + "魂印派生：" + "；".join(sm_lines) + "）"

    mint_line = " / ".join((m.get("name") or "") for m in (view.get("mintmarks") or []) if m) or "（无）"
    diff = ""
    if own.get("mints"):
        want = list(own["mints"])
        used = [m.get("name") for m in (view.get("mintmarks") or []) if m]
        if used and sorted(used) != sorted(want):
            diff = f"　※ 与专属推荐不同（推荐：{' / '.join(want)}）—— 按你给的来，没替换"
    infer_line = ""
    if inferred:
        infer_line = "\n※ 推理补全：" + "；".join(
            f"{x['series']}→{x['picked']}（{x['reason']}，你没说具体哪条）" for x in inferred
        )
    gw = [w for w in (view.get("warn") or []) if "宝石" in str(w)]
    gw_txt = ("\n⚠ " + "\n⚠ ".join(str(w) for w in gw)) if gw else ""
    upload_hint = ""
    if uploads and prep.get("is_generic_call"):
        authors = [u["author"] for u in uploads if u.get("author")]
        au_txt = f"（作者：{'/'.join(authors[:3])}）" if authors else ""
        upload_hint = (
            f"\n📌 提示：图库已有 {len(uploads)} 套群友实拍配置投稿{au_txt}，"
            f"如需看原图可调用 seer_player_config。"
        )
    head = f"（已生成 {view['pet']['name']} 的配置图" if sent else "配置图渲染好了但发送失败"
    return (
        f"{head}{note}。{infer_line}\n"
        f"刻印：{mint_line}{diff}\n"
        f"性格：{view['base'].get('nature') or '—'} ｜ 学习力：{ev or '0'}\n"
        f"六项：{six}）{gw_txt}{upload_hint}"
    )


def apply_config_tweak(
    kb: Any,
    base: dict[str, Any],
    changes: str,
    name: str = "",
) -> dict[str, Any]:
    """在上一张配置图缓存上应用增量修改，返回新的 view 与缓存快照。"""
    cur = dict(base)
    if name and name.strip():
        cur["name"] = name.strip()

    ev_map: dict[str, int] = {}
    for piece in str(cur.get("ev") or "").replace("，", ",").split(","):
        piece = piece.strip()
        if "=" in piece:
            kk, vv = piece.split("=", 1)
            kk = STAT_ALIAS.get(kk.strip(), kk.strip())
            if vv.strip().lstrip("-").isdigit():
                ev_map[kk] = int(vv)

    applied: list[str] = []
    failed: list[str] = []
    targets: dict[str, int] = {}
    ev_touched: set[str] = set()

    for raw in str(changes or "").replace("，", ",").replace(";", ",").split(","):
        piece = raw.strip()
        if not piece or "=" not in piece:
            continue
        key, _, val = piece.partition("=")
        key = key.strip()
        val = val.strip()
        kl = key.lower()

        if kl.startswith("ev:"):
            kk = STAT_ALIAS.get(key[3:].strip(), key[3:].strip())
            if val.lower() in ("max", "满", "拉满"):
                ev_map[kk] = 252
                ev_touched.add(kk)
                applied.append(f"{kk} 学习力拉满 252")
            elif val.isdigit():
                ev_map[kk] = int(val)
                ev_touched.add(kk)
                applied.append(f"{kk} 学习力 → {val}")
            else:
                failed.append(piece)
            continue

        if kl.startswith("mint") and kl[4:].isdigit():
            idx = int(kl[4:]) - 1
            if 0 <= idx < 3:
                mm = list(cur.get("mints") or [])
                while len(mm) < 3:
                    mm.append("")
                mm[idx] = val
                cur["mints"] = mm
                applied.append(f"第{idx + 1}个刻印 → {val}")
            continue

        if kl.startswith("gem") and kl[3:].isdigit():
            idx = int(kl[3:]) - 1
            if 0 <= idx < 3:
                gg = list(cur.get("gems") or [])
                while len(gg) < 3:
                    gg.append("")
                gg[idx] = val
                cur["gems"] = gg
                applied.append(f"第{idx + 1}颗宝石 → {val or '（清空）'}")
            continue

        if kl in ("nature", "性格"):
            cur["nature"] = val
            applied.append(f"性格 → {val}")
            continue
        if kl in ("suit", "套装"):
            cur["suit"] = val
            applied.append(f"套装 → {val}")
            continue
        if kl in ("title", "称号"):
            cur["title"] = val
            applied.append(f"称号 → {val}")
            continue
        if kl in ("eye", "目镜"):
            cur["eye"] = val
            applied.append(f"目镜 → {val}")
            continue
        if kl in ("team_skip", "战队"):
            cur["team_skip"] = val
            applied.append(f"战队跳过 → {val}")
            continue
        if kl in ("soulmod", "魂印"):
            cur.update(kb.parse_soulmod_str(val))
            applied.append(f"魂印派生 → {val or '无'}")
            continue

        kk = STAT_ALIAS.get(key, kl)
        if kk in ("atk", "def", "sp_atk", "sp_def", "spd", "hp") and val.lstrip("-").isdigit():
            targets[kk] = int(val)
            continue
        failed.append(piece)

    ev_cap = 510
    total = sum(v for v in ev_map.values() if v > 0)
    if total > ev_cap:
        over = total - ev_cap
        flexible = [k for k, v in ev_map.items() if k not in ev_touched and v > 0]
        squeezed: list[str] = []
        if not flexible:
            return {
                "ok": False,
                "error": (
                    f"改完学习力总和 {total}，超过 {ev_cap} 上限；"
                    "而且这轮指定的项全是固定项，没地方挤。"
                    "请同时指定要削哪一项，比如 `ev:spd=252,sp_atk=4`。"
                ),
            }
        flex_total = sum(ev_map[k] for k in flexible)
        for k in flexible:
            cut = min(ev_map[k], round(over * ev_map[k] / flex_total)) if flex_total else 0
            if cut > 0:
                ev_map[k] -= cut
                squeezed.append(f"{k}-{cut}")
                over -= cut
        for k in flexible:
            if over <= 0:
                break
            cut = min(ev_map[k], over)
            if cut > 0:
                ev_map[k] -= cut
                over -= cut
        ev_map = {k: v for k, v in ev_map.items() if v > 0}
        if squeezed:
            applied.append("（超 510，从 " + "、".join(squeezed) + " 挤占）")

    def _query_view(ev_str_val: str) -> dict[str, Any]:
        return kb.config_view(
            cur["name"],
            talent=int(cur.get("talent") or 31),
            nature=cur.get("nature") or "",
            ev=ev_str_val,
            mints=list(cur.get("mints") or []),
            gems=list(cur.get("gems") or []),
            suit=cur.get("suit") or "",
            title=cur.get("title") or "",
            eye=cur.get("eye") or "",
            team_skip=cur.get("team_skip") or "",
            hpup=int(cur.get("hpup") or 20),
            soulmod_pct=float(cur.get("soulmod_pct") or 0),
            soulmod_atk_diff=int(cur.get("soulmod_atk_diff") or 0),
            soulmod_average=bool(cur.get("soulmod_average")),
            soulmod_double_def_pct=float(cur.get("soulmod_double_def_pct") or 0),
            soulmod="",
        )

    if targets:
        for kk, want in targets.items():
            others = {a: b for a, b in ev_map.items() if a != kk}
            other_sum = sum(others.values())

            def _budget(ev_try: int) -> dict[str, int]:
                room = max(0, ev_cap - ev_try)
                if other_sum <= room or other_sum == 0:
                    return dict(others)
                ratio = room / other_sum
                scaled = {a: int(b * ratio) for a, b in others.items()}
                left = room - sum(scaled.values())
                if scaled and left > 0:
                    big = max(scaled, key=lambda x: scaled[x])
                    scaled[big] += left
                return scaled

            best_ev, best_val, best_gap = None, None, None
            for ev_try in range(0, 253, 4):
                trial = _budget(ev_try)
                trial[kk] = ev_try
                tv = _query_view(",".join(f"{a}={b}" for a, b in trial.items()))
                if not tv.get("found"):
                    break
                row = next((b for b in tv["battle"] if b["key"] == kk), None)
                if not row:
                    break
                gap = abs(int(row["value"]) - want)
                if best_gap is None or gap < best_gap:
                    best_ev, best_val, best_gap = ev_try, int(row["value"]), gap
                if best_gap == 0:
                    break
            if best_ev is not None:
                ev_map[kk] = best_ev
                if best_gap == 0:
                    applied.append(f"{kk} 目标 {want} → 学习力 {best_ev}（正好 {best_val}）")
                elif best_val > want:
                    min_val = None
                    try:
                        other_ev = ",".join(f"{a}={b}" for a, b in ev_map.items() if a != kk)
                        v0 = _query_view(f"{other_ev},{kk}=0" if other_ev else f"{kk}=0")
                        r0 = next((b for b in v0.get("battle") or [] if b["key"] == kk), None)
                        min_val = int(r0["value"]) if r0 else None
                    except Exception:
                        min_val = None
                    floor_v = min_val if min_val is not None else best_val
                    applied.append(
                        f"{kk} 目标 {want} 达不到：学习力降到 0 也还有 {floor_v}，"
                        f"比目标高 {floor_v - want}（套装/称号/魂印加成效力把它抬上去了）"
                    )
                elif best_ev >= 252:
                    applied.append(
                        f"{kk} 目标 {want} 达不到：学习力刷满 252 也只能到 {best_val}，"
                        f"比目标低 {want - best_val}（这个配置该项上限就是 {best_val}）"
                    )
                else:
                    applied.append(
                        f"{kk} 目标 {want} → 学习力 {best_ev}（实际 {best_val}，差 {best_gap}）"
                    )

    ev_str = ",".join(f"{a}={b}" for a, b in ev_map.items()) or "0"
    cur["ev"] = ev_str
    view = _query_view(ev_str)
    if not view.get("found"):
        return {"ok": False, "error": view.get("empty_hint") or "改完之后算不出来了"}
    return {"ok": True, "view": view, "cache": cur, "applied": applied, "failed": failed}


def format_config_tweak_reply(res: dict[str, Any], sent: bool) -> str:
    """组装 seer_config_tweak 文字回执。"""
    view = res["view"]
    applied = res.get("applied") or []
    failed = res.get("failed") or []
    six = " / ".join(f"{b['cn']}{b['value']}" for b in view.get("battle") or [])
    gw = [w for w in (view.get("warn") or []) if "宝石" in str(w)]
    gw_txt = ("\n⚠ " + "\n⚠ ".join(str(w) for w in gw)) if gw else ""
    done = "；".join(applied) if applied else "没有识别到有效修改"
    bad = ("　未识别：" + "、".join(failed)) if failed else ""
    if sent:
        return f"（已按 {done} 重新出图。六项：{six}{bad}）{gw_txt}"
    return f"改完了但发送失败。{done}。六项：{six}{bad}{gw_txt}"
