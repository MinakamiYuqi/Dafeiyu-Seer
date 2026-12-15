# -*- coding: utf-8 -*-
"""Pet profiles, soulmarks, effects, skill parsing, tags, and king roster."""
from __future__ import annotations

import ast
import logging
import os
import re
import shutil
import sqlite3
import threading
import time
from typing import Any

from .glossary_alias import GlossaryAliasMixin

logger = logging.getLogger(__name__)

_STAT_KEYS = ("atk", "def", "sp_atk", "sp_def", "spd", "hp")
DELETE_FACTS_MAX_HITS = 20
DELETE_FACTS_MIN_KEYWORD = 2


class PetsSkillsMixin:
    def pet_stats(self, pet_id: int) -> dict[str, Any]:
        """种族值：有觉醒/进阶形态时优先返回觉醒后数值。"""
        both = self.pet_stats_both(pet_id)
        return both.get("awakened") or both.get("base") or {}


    def pet_stats_both(self, pet_id: int) -> dict[str, dict[str, Any]]:
        """同时取觉醒前/觉醒后两套种族值。"""
        out: dict[str, dict[str, Any]] = {}
        base = self._q(
            "select atk, def, sp_atk, sp_def, spd, hp, percent from pet_base_stats where id=?", (pet_id,)
        )
        # ① 手册优先（2026-11-06）：pets.db 的 New* 字段就是觉醒后种族值，
        #    全库 28 只非空，和 seerapi.pet_advance 的 28 条完全对应，
        #    且手册更新更贴近游戏内手册。seerapi 作为回退。
        mrow = self._manual_pet_row(pet_id)
        if mrow and len(mrow) >= 19:
            _, _n, _t, m_atk, m_spatk, m_def, m_spdef, m_spd, m_hp = mrow[:9]
            n_atk, n_def, n_spatk, n_spdef, n_spd, n_hp = mrow[13:19]
            if any(v for v in (m_atk, m_spatk, m_def, m_spdef, m_spd, m_hp)):
                out["base"] = {
                    "atk": m_atk, "def": m_def, "sp_atk": m_spatk,
                    "sp_def": m_spdef, "spd": m_spd, "hp": m_hp, "percent": 0,
                }
            if any(v for v in (n_atk, n_def, n_spatk, n_spdef, n_spd, n_hp)):
                out["awakened"] = {
                    "atk": n_atk, "def": n_def, "sp_atk": n_spatk,
                    "sp_def": n_spdef, "spd": n_spd, "hp": n_hp, "percent": 0,
                }
            if out:
                return out
        # ② seerapi 回退
        if base:
            r = base[0]
            d = {k: r[i] for i, k in enumerate(_STAT_KEYS)}
            d["percent"] = r[6]
            out["base"] = d
        adv = self._q(
            """select a.atk, a.def, a.sp_atk, a.sp_def, a.spd, a.hp, a.percent
               from pet_advance pa join pet_advance_base_stats a on a.id = pa.id
               where pa.pet_id = ?""",
            (pet_id,),
        )
        if adv:
            r = adv[0]
            d = {k: r[i] for i, k in enumerate(_STAT_KEYS)}
            d["percent"] = r[6]
            out["awakened"] = d
        return out


    def pet_intro(self, pet_id: int) -> str:
        rows = self._q("select introduction from pet_encyclopedia_entry where id=?", (pet_id,))
        return (rows[0][0] or "") if rows else ""


    def _has_col(self, table: str, col: str) -> bool:
        """该表是否有这一列（兼容旧版 seerapi：缺列时不能硬写进 SQL）。"""
        try:
            return any(str(r[1]) == col for r in self._q(f"pragma table_info({table})"))
        except Exception:
            return False


    def pet_soulmarks(self, pet_id: int) -> list[str]:
        """魂印文本；有觉醒形态时标注【觉醒前】/【觉醒后】，觉醒后优先。

        **兼容旧版 seerapi**：老库的 soulmark 表可能没有 is_adv 列，
        直接写 coalesce(s.is_adv,0) 会让整条 SQL 报 no such column，
        结果连觉醒前魂印都查不到（实测旧库返回空列表）。
        这里按「有 is_adv → 用 is_adv／没有 → 用 pet_advance 表反推」逐级降级。
        """
        # ① 基础魂印（只依赖必然存在的列）
        rows = self._q(
            "select s.id, s.desc from petsoulmarklink l "
            "join soulmark s on s.id = l.soulmark_id where l.pet_id=?",
            (pet_id,),
        )
        rows = [(int(i), d) for i, d in rows if d]
        if not rows:
            return []
        if len(rows) == 1:
            return [rows[0][1]]

        # ② 判定「哪些是觉醒后」：优先 is_adv，其次 pet_advance，最后按长度粗排
        adv_ids: set[int] = set()
        if self._has_col("soulmark", "is_adv"):
            for sid, flag in self._q(
                "select id, coalesce(is_adv,0) from soulmark where id in (%s)"
                % ",".join("?" * len(rows)), tuple(i for i, _ in rows)
            ):
                if flag:
                    adv_ids.add(int(sid))
        if not adv_ids and self._has_col("pet_advance", "soulmark_id"):
            try:
                for (sid,) in self._q(
                    "select soulmark_id from pet_advance where pet_id=?", (pet_id,)
                ):
                    if sid is not None:
                        adv_ids.add(int(sid))
            except Exception:
                pass
        # 多个魂印但「没有任何一个标 is_adv」时，通常不是觉醒关系，
        # 而是同一精灵的多版本文案（如倪克斯 #4329 的 #1555/#1735）。
        # 这种情况**不要**乱标觉醒前/后，直接按原顺序列出并注明。
        if not adv_ids and len(rows) > 1 and self._has_col("soulmark", "is_adv"):
            got_any_flag = False
            for sid, flag in self._q(
                "select id, coalesce(is_adv,0) from soulmark where id in (%s)"
                % ",".join("?" * len(rows)), tuple(i for i, _ in rows)
            ):
                if flag:
                    got_any_flag = True
                    break
            if not got_any_flag:
                # 都是非觉醒：并列列出，不加觉醒标注
                return ["（本库该精灵有多版魂印文案，均非觉醒形态，按库内顺序列出）"] + [
                    d for _, d in rows
                ]

        guess = False
        if not adv_ids and len(rows) > 1:
            # ③ 最后兜底：多数觉醒后描述更长（实测 24/27≈89%，3 只反例），
            # 所以这里只作「猜测」并显式标注，不让它冒充确定结论。
            adv_ids = {max(rows, key=lambda x: len(x[1]))[0]}
            guess = True

        out = []
        for sid, d in rows:
            if sid in adv_ids:
                out.append(("【觉醒后】" if not guess else "【觉醒后·推测】") + d)
            else:
                out.append(("【觉醒前】" if not guess else "【觉醒前·推测】") + d)
        out.sort(key=lambda x: 0 if "觉醒后" in x[:8] else 1)  # 觉醒后优先
        if guess:
            out.insert(0, "（本库缺少觉醒标记，以下按描述长度推测，准确率约 89%，仅供参考）")
        return out


    def soulmark_effect_search(self, keyword: str, limit: int = 5) -> list[dict[str, str]]:
        """按效果关键词搜魂印正文，回答「哪些精灵的魂印写了这个效果」。

        为什么单独要这个方法：像「非真实伤害减少」这类效果散落在
        soulmark 表（魂印）里，而 effect_lookup 只查专属效果表，
        根本搜不到魂印——数据在库里，检索面却没覆盖。
        """
        kw = str(keyword or "").strip()
        if not kw:
            return []
        kws = self._expand_keyword(kw)
        try:
            cond = " or ".join("s.desc like ?" for _ in kws)
            args = [f"%{x}%" for x in kws] + [max(int(limit) * 4, 12)]
            rows = self._q(
                """select pe.name, pe.id, s.desc, coalesce(s.is_adv, 0)
                   from soulmark s
                   join petsoulmarklink l on l.soulmark_id = s.id
                   join pet pe on pe.id = l.pet_id
                   where """
                + cond
                + """ order by coalesce(s.is_adv, 0) desc limit ?""",
                tuple(args),
            )
        except Exception:
            return []
        out: list[dict[str, str]] = []
        seen: set[int] = set()
        for pname, pid, desc, adv in rows:
            try:
                pid = int(pid)
            except Exception:
                continue
            if pid in seen:
                continue
            d = self._strip_html(desc or "")
            if not d:
                continue
            hit_kw = next((x for x in kws if x in d), kw)
            segs = [x for x in re.split(r"[|｜]", d) if hit_kw in x]
            base = segs[0].strip() if segs else d
            if len(base) > 160:
                idx = base.find(hit_kw)
                start = max(0, idx - 50) if idx >= 0 else 0
                base = ("…" if start else "") + base[start: start + 150]
            seen.add(pid)
            out.append({
                "pet": str(pname or ""),
                "pet_id": str(pid),
                "snippet": base,
                "tier": "觉醒后" if adv else "",
                "via": "" if hit_kw == kws[0] else hit_kw,
            })
            if len(out) >= int(limit):
                break
        return out


    @staticmethod
    def _strip_html(text: str) -> str:
        import re as _re

        t = _re.sub(r"<[^>]+>", "", str(text or ""))
        return t.replace("&nbsp;", " ").strip()


    def pet_soulmark_forms(self, pet_id: int) -> list[dict[str, str]]:
        """魂印形态：觉醒前 / 觉醒后 / 强化 / 羁绊强化，全部按 display 表区分。"""
        rows = self._q(
            """select s.desc, coalesce(s.pve_effective, 0), d.display_kind
               from pet_soulmark_display d
               join soulmark s on s.id = d.soulmark_id
               where d.pet_id=?
               order by case d.display_kind
                          when 'partner_upgrade' then 0
                          when 'intensified' then 1
                          when 'advance' then 2
                          else 3 end, d.display_order""",
            (pet_id,),
        )
        label = {
            "base": "觉醒前", "advance": "觉醒后",
            "intensified": "强化版", "partner_upgrade": "羁绊强化",
        }
        out = []
        for desc, pve, kind in rows:
            if not desc:
                continue
            out.append({
                "form": label.get(str(kind), str(kind)),
                "desc": str(desc),
                "pve": "PVE 有效" if pve else "PVE 无效",
            })
        if out:
            for i, item in enumerate(out):
                item["primary"] = "1" if i == 0 else ""
            return out
        # 回退：display 表没有记录时按 is_adv 判断
        legacy = self._q(
            """select s.desc, coalesce(s.is_adv, 0), coalesce(s.pve_effective, 0)
               from petsoulmarklink l join soulmark s on s.id = l.soulmark_id
               where l.pet_id=? order by coalesce(s.is_adv, 0) desc""",
            (pet_id,),
        )
        legacy = [x for x in legacy if x[0]]
        if not legacy:
            return []
        # ★ 只有一版魂印时不要标「觉醒前/后」——那会暗示还有另一版。
        #   实例：#3311 圣光灵神 的觉醒只换了种族值和技能组，魂印 638 一动没动
        #   （28 只觉醒精灵里唯一一只魂印不变的）。旧逻辑看 soulmark.is_adv=1
        #   就标成「觉醒后」，让人以为存在两个版本，和玩家认知冲突。
        if len(legacy) == 1:
            d, _adv, pve = legacy[0]
            return [{
                "form": "当前",
                "desc": str(d),
                "pve": "PVE 有效" if pve else "PVE 无效",
            }]
        return [
            {"form": "觉醒后" if adv else "觉醒前", "desc": str(d),
             "pve": "PVE 有效" if pve else "PVE 无效"}
            for d, adv, pve in legacy if d
        ]


    def pet_partner_upgrade(self, pet_id: int) -> list[dict[str, str]]:
        """精灵羁绊（伙伴）带来的魂印强化：强化前 / 强化后。"""
        rows = self._q(
            """select u.before_description, u.after_description, g.name, g.required_pet_count
               from pet_partner_upgrade u
               left join pet_partner_group g on g.group_id = u.group_id
               where u.pet_id=?""",
            (pet_id,),
        )
        out = []
        for before, after, gname, need in rows:
            out.append({
                "group": str(gname or ""),
                "need": str(need or ""),
                "before": self._strip_html(before),
                "after": self._strip_html(after),
            })
        return out


    @staticmethod
    def _is_cjk(ch: str) -> bool:
        return bool(ch) and "\u4e00" <= ch <= "\u9fff"


    def _name_standalone(self, name: str, text: str) -> bool:
        """判断 name 是否在 text 里以「独立词」形式出现过。

        中文没有词边界，上游 SeerAPI 用 text_exact_name 规则按字面把专属名词
        挂到精灵身上，就会把「已损失体力值」里的「失体」当成名词「失体」。

        按字长分层（2026-11-03 定稿）：
          · **≥3 字 → 直接算独立词。** 长词几乎不可能是更长词的片段；
            实测「强制执行」（4字）在萨芙凯特/无为觉者/圣光莫妮卡/教皇 四处
            都是「并强制执行命中效果」这种正常用法，用几何规则会全部误杀。
          · **2 字 → 几何校验**：前后都是汉字 → 判为片段（不是独立词）。
            例：「已损失体力值」里的「失体」、「无限战意」末尾的「战意」。
            边界侧（before/after 为空）按汉字处理，宁可漏也不错挂。
          · **1 字 → 由 pet_effects 的「只信 direct_pet_glossary」策略处理**，
            不走这里（「星盘转动1刻」的量词「刻」无法用几何规则区分）。
        """
        if not name or not text:
            return False
        if len(name) >= 3:
            return True
        i = 0
        while True:
            i = text.find(name, i)
            if i < 0:
                return False
            before = text[i - 1] if i > 0 else ""
            after = text[i + len(name)] if i + len(name) < len(text) else ""
            b_cjk = self._is_cjk(before) if before else False
            a_cjk = self._is_cjk(after) if after else False
            if not b_cjk and not a_cjk:
                return True
            i += 1


    def pet_effects(self, pet_id: int) -> list[dict[str, str]]:
        """精灵专属名词（魂印/技能里提到的「弥沦之镜」「神途之熠」这类）。

        ⚠️ 2026-11-06 修复：seerapi 已经把 pet_special_effect（带 primary_rule 的
        宽表、靠名字子串匹配）换成了 petglossaryentrylink + glossary_entry 的
        精确关联。**旧表在新库里根本不存在**，_q 吞掉异常后返回空 ——
        于是所有专属名词查询静默失效，「神途之熠」「神魂之器」全查不到，
        pet_terms() 的 defined 永远是空列表。

        新表是精确关联（一个 pet_id 直接指向 glossary_entry_id），不存在
        旧表那种「已损失体力值」→「失体」的子串误挂，所以不需要独立词校验。
        旧表逻辑保留在 _pet_effects_legacy 里，兼容还没升级的库。
        """
        # ① 手册优先（2026-11-06）：effectDes 643 条 vs seerapi 598 条，
        #    关联在 monster 字段（510 单值 + 5 条逗号分隔）
        mrows = self._manual_q(
            "effectDes",
            """select id, kinddes, desc from effectDes
               where ',' || replace(monster, ' ', '') || ',' like ?
               order by id""",
            (f"%,{pet_id},%",),
        )
        if mrows:
            return [
                {"name": r[1], "desc": (r[2] or "").strip(), "rule": "manual"}
                for r in mrows
                if r[1]
            ]
        # ② seerapi 回退
        rows = self._q(
            """select g.name, g.desc from petglossaryentrylink l
               join glossary_entry g on g.id = l.glossary_entry_id
               where l.pet_id = ? order by g.id""",
            (pet_id,),
        )
        if rows:
            return [
                {"name": r[0], "desc": (r[1] or "").strip(), "rule": "direct_pet_glossary"}
                for r in rows
                if r[0]
            ]
        return self._pet_effects_legacy(pet_id)


    def _pet_effects_legacy(self, pet_id: int) -> list[dict[str, str]]:
        """旧版 seerapi 的 pet_special_effect 路径（含子串误挂校验）。"""
        rows = self._q(
            """select name, description, coalesce(primary_rule, '') from pet_special_effect
               where pet_id=? order by sort_id""",
            (pet_id,),
        )
        if not rows:
            return []
        try:
            marks_list = list(self.pet_soulmarks(pet_id) or [])
            # 专属名词不一定只写在魂印里，很多是写在技能效果里的，
            # 所以把该精灵所有技能的效果文本也纳入校验，避免误删。
            try:
                skill_ids = [r[0] for r in self._q(
                    "select skill_id from skillinpetorm where pet_id=?", (pet_id,))]
                for effs in self.skill_effects_map(skill_ids).values():
                    marks_list.extend(effs)
            except Exception:
                pass
        except Exception:
            marks_list = []
        out: list[dict[str, str]] = []
        for name, desc, rule in rows:
            if not name:
                continue
            if rule != "direct_pet_glossary":
                # 单字词（刻/辛/幕/烛）：text_exact_name 完全不可靠。
                # 实例「刻」：「星盘转动1刻」里的「1刻」被当成专属名词「刻」，
                # 前[1]后[，] 前后都不是汉字，几何校验放过了它 —— 但那是量词。
                # 这 4 个单字词在库里都有 direct_pet_glossary 的真主人，
                # 丢掉 text 版本不会丢信息，所以单字词只信 direct。
                if len(name) < 2:
                    continue
                if marks_list and not any(self._name_standalone(name, t) for t in marks_list):
                    continue
            out.append({"name": name, "desc": (desc or "").strip(), "rule": rule})
        return out


    def mentioned_effects(self, pet_id: int, text: str) -> list[dict[str, str]]:
        """魂印/技能原文里提到的专属效果，自动展开定义。"""
        text = text or ""
        return [e for e in self.pet_effects(pet_id) if e["name"] and e["name"] in text]


    def term_lookup_any(self, keyword: str) -> dict[str, Any]:
        """先按「专属名词/术语」精确找，再退回精灵名。"""
        kw = (keyword or "").strip()
        if not kw:
            return {}
        # 1) 专属名词（2026-11-06 修：旧表 pet_special_effect 已被
        #    petglossaryentrylink + glossary_entry 取代，查旧表永远返回空）
        rows = self._q(
            """select g.name, pe.name, g.desc from petglossaryentrylink l
               join glossary_entry g on g.id = l.glossary_entry_id
               left join pet pe on pe.id = l.pet_id
               where g.name = ? limit 3""",
            (kw,),
        )
        hits = [{"name": r[0], "pet": r[1], "desc": (r[2] or "").strip()} for r in rows]
        if hits:
            return {"kind": "effect", "items": hits}
        # 2) 术语库
        rows = self._q(
            "select name, desc from glossary_entry where name=? limit 3", (kw,)
        )
        if rows:
            return {"kind": "glossary",
                    "items": [{"pet": "", "name": r[0], "desc": (r[1] or "").strip()} for r in rows]}
        # 3) 模糊
        rows = self._q(
            """select g.name, pe.name, g.desc from petglossaryentrylink l
               join glossary_entry g on g.id = l.glossary_entry_id
               left join pet pe on pe.id = l.pet_id
               where g.name like ? limit 3""",
            (f"%{kw}%",),
        )
        if rows:
            return {"kind": "effect_fuzzy",
                    "items": [{"name": r[0], "pet": r[1], "desc": (r[2] or "").strip()} for r in rows]}
        rows = self._q("select name, desc from glossary_entry where name like ? limit 3", (f"%{kw}%",))
        if rows:
            return {"kind": "glossary_fuzzy",
                    "items": [{"pet": "", "name": r[0], "desc": (r[1] or "").strip()} for r in rows]}
        # 4) 官方词条查不到 → 转玩家确认过的 facts（换源，不是换关键词）
        #    2026-11-02：「本次在场」这类术语 effectDes 没有独立词条，
        #    只有 kb.facts 里写清了判定（连续在场回合算、切走清零重算）。
        #    只在 glossary 里换关键词打转会直接漏掉。
        facts = self._facts_by_keyword(kw, limit=3)
        if facts:
            return {"kind": "facts",
                    "items": [{"pet": "", "name": t, "desc": (c or "").strip()}
                              for t, c in facts]}
        return {}


    def _facts_by_keyword(self, kw: str, limit: int = 3) -> list[tuple[str, str]]:
        """在 kb.facts 里按 topic/正文搜（官方词条缺失时的兜底源）。"""
        k = (kw or "").strip()
        if not k or len(k) < 2:
            return []
        try:
            rows = self._kb.execute(
                """select topic, content from facts
                   where topic like ? or content like ?
                   order by (case when topic like ? then 0 else 1 end), updated_at desc
                   limit ?""",
                (f"%{k}%", f"%{k}%", f"%{k}%", int(limit)),
            ).fetchall()
        except sqlite3.Error:
            return []
        return [(str(r[0] or ""), str(r[1] or "")) for r in rows]


    def icon_png_for_name(self, name: str) -> tuple[int, bytes] | None:
        """按名词名取「战斗中显示的专属图标」（effectIcon/{id}.png）。"""
        kw = (name or "").strip()
        if not kw:
            return None
        ids: list[int] = []
        row = self._q("select id from glossary_entry where name=?", (kw,))
        if row:
            ids.append(int(row[0][0]))
        # 2026-11-06：pet_special_effect 已被 petglossaryentrylink 取代，
        # 旧查询返空不影响结果（glossary_entry 那条已覆盖同名名词）。
        rows = self._q(
            """select l.glossary_entry_id from petglossaryentrylink l
               join glossary_entry g on g.id = l.glossary_entry_id
               where g.name = ? limit 5""",
            (kw,),
        )
        ids.extend(int(r[0]) for r in rows)
        for eid in dict.fromkeys(ids):
            hit = self._q(
                """select soulmark_id, icon_png from soulmark_icon
                   where icon_png_available=1 and icon_png is not null
                     and icon_asset_url like ? limit 1""",
                (f"%effectIcon/{eid}.png%",),
            )
            if hit:
                blob = hit[0][1]
                if isinstance(blob, (bytes, bytearray)):
                    return int(eid), bytes(blob)
        return None


    def soulmark_icon_png(self, pet_id: int) -> tuple[int, bytes] | None:
        """取该精灵魂印图标的 PNG 原始字节（库里存的是 blob）。"""
        rows = self._q(
            """select soulmark_id, icon_png from soulmark_icon
               where pet_id=? and icon_png_available=1 and icon_png is not null
               order by soulmark_id desc limit 1""",
            (pet_id,),
        )
        if not rows:
            return None
        smid, blob = rows[0]
        data = blob if isinstance(blob, (bytes, bytearray)) else None
        if not data:
            return None
        return int(smid), bytes(data)


    def pet_terms(self, pet_id: int) -> dict[str, list[dict[str, str]]]:
        """某精灵的全部专属名词：已收录的 + 文中提到但库中没有定义的。"""
        defined = self.pet_effects(pet_id)
        defined_names = {d["name"] for d in defined}

        texts: list[str] = []
        texts.extend(self.pet_soulmarks(pet_id))
        for sk in self.pet_skills(pet_id, 20):
            if sk.get("info"):
                texts.append(sk["info"])
        blob = " ".join(texts)

        import re as _re
        noisy = _re.compile(r"(结束|开始|触发|减少|提升|增加|附加|状态|技能|属性|伤害|能力|体力|对手|自身|命中|威力|先制|回合|效果)")

        stop = {"吸取", "反弹", "执行", "达到", "登场", "己方", "然后", "护盾", "害怕",
                "全属性", "弱点", "命中", "闪避", "免疫", "强化", "弱化", "异常"}

        mentioned: list[dict[str, str]] = []
        if blob:
            rows = self._q("select name, desc from glossary_entry where length(name)>=2 and length(name)<=8")
            for name, desc in rows:
                if name in defined_names or not name:
                    continue
                if noisy.search(name):
                    continue
                if name in stop:
                    continue
                if name in blob:
                    mentioned.append({"name": name, "desc": (desc or "").strip()})
                    if len(mentioned) >= 8:
                        break
        return {"defined": defined, "mentioned": mentioned}


    # 同一个机制在手册里常有多种写法，按字面搜会漏。玩家确认（2026-10-28）：
    # 「免疫秒杀」在库里至少三种表述，光搜这个短语只能查到琉梦和玄武。
    _EFFECT_SYNONYMS = {
        "免疫秒杀": (
            "免疫秒杀",                                   # 琉梦「希望」、玄武魂印
            "秒杀效果改为",                               # 咤克斯：把秒杀转成魔王咒怨
            "不会被对方以伤害、恢复以外的形式改变",        # 阿克希亚「霜域血装」
            "免疫下次受到的秒杀",
            "免疫一击必杀",
        ),
        "秒杀": ("秒杀", "瞬杀"),
        "免疫异常": ("免疫异常", "免疫受到的异常", "免疫异常状态"),
        "锁伤": ("锁伤", "伤害不超过", "最高不超过"),
    }


    @classmethod
    def _expand_keyword(cls, kw: str) -> list[str]:
        """把查询词扩成同义说法列表；没有同义组就原样返回。"""
        kw = str(kw or "").strip()
        if not kw:
            return []
        for head, variants in cls._EFFECT_SYNONYMS.items():
            if kw == head or kw in head or head in kw:
                return list(dict.fromkeys([kw, *variants]))
        return [kw]


    def effect_lookup(self, name: str, limit: int = 5) -> list[dict[str, str]]:
        """按效果名/描述反查：哪只精灵的专属效果。

        支持同义扩展：搜「免疫秒杀」会一并搜「秒杀效果改为…」
        「体力不会被对方以伤害、恢复以外的形式改变」等等价表述。
        """
        kws = self._expand_keyword(name)
        out: list[dict[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for kw in kws:
            rows = self._q(
                """select g.name, pe.name, g.desc from petglossaryentrylink l
                   join glossary_entry g on g.id = l.glossary_entry_id
                   left join pet pe on pe.id = l.pet_id
                   where g.name like ? or g.desc like ? limit ?""",
                (f"%{kw}%", f"%{kw}%", limit),
            )
            for pname, ename, desc in rows:
                key = (str(pname), str(ename))
                if key in seen:
                    continue
                seen.add(key)
                out.append({
                    "effect": ename,
                    "pet": pname,
                    "desc": (desc or "").strip(),
                    "via": "" if kw == kws[0] else kw,
                })
        if not out:
            for kw in kws:
                rows = self._q(
                    "select name, desc from glossary_entry where name like ? or desc like ? limit ?",
                    (f"%{kw}%", f"%{kw}%", limit),
                )
                for ename, desc in rows:
                    key = ("", str(ename))
                    if key in seen:
                        continue
                    seen.add(key)
                    out.append({
                        "effect": ename, "pet": "", "desc": (desc or "").strip(),
                        "via": "" if kw == kws[0] else kw,
                    })
        return out[:limit]


    # ────────────────────────────────────────────────────────────
    # 语义层：pet_view —— bot 和 CLI 共用的唯一判定源
    #
    # 背景（2026-11-03）：pet 这个功能原来两边各写一份渲染，
    # 判定逻辑（形态选择、同名警告、数据不全警告）被复制成两份，
    # 改一处就漏一处。实测已经分叉过两次：
    #   · CLI 加了〔同名多形态〕提示，bot 侧没有 → bot 照样选错形态
    #   · bot 加了「完全同名的是老形态」警告，CLI 侧没有 → DSH 看不到
    #
    # 分层的原则：
    #   ① 数据层   pet_stats / pet_skills …        共用（本来就在 db.py）
    #   ② 语义层   pet_view                        共用（本方法）
    #   ③ 呈现层   cmd_pet / seer_pet              各自排版，只管详略和符号
    #
    # 所以「判定」只在②写一次，不会再分叉；
    # 而「列几条技能、用什么符号」属于③，两边各管各的，
    # 漏了只是不好看，不会给出矛盾答案。
    # ────────────────────────────────────────────────────────────
    def pet_view(self, name: str, limit: int = 20) -> dict[str, Any] | None:
        """精灵全景的语义层：只产结构化数据，不做任何排版。

        返回里以 `_` 结尾命名的字段（form_hint / exact_warn / alias_note /
        sparse_warn …）是**必须被两边呈现**的判定结果，
        呈现层若漏渲染它们，selftest 应当报警（见 cmd_selftest 的契约检查）。
        """
        from typing import Any as _Any  # 局部别名，避免与外部签名冲突

        hits = self.find_pets(name, limit=limit)
        if not hits:
            return None

        pid, pname = hits[0]
        key = str(name or "").strip()

        view: dict = {
            "pid": pid,
            "name": pname,
            "query": key,
            "candidates": [(i, n) for i, n in hits],
            "types": self.pet_types(pid) or [],
            "stats": None,
            "stats_base": None,
            "stats_label_awakened": False,
            "soulmark_forms": [],
            "soulmark_bonus": [],
            "soulmark_refs": [],
            "effects": [],
            "skills": [],
            "skills_grouped": {},
            "intro": "",
            "moveset": None,
            "aliases": [],
            "pet_rules": [],
            # ── 判定字段（两边必须渲染）──
            "form_hint": None,
            "exact_warn": None,
            "alias_note": None,
            "alias_chain_hint": None,
            "other_aliases_hint": None,
            "sparse_warn": None,
        }

        # ① 俗称命中 → 进化链提示
        #   ★ 2026-11-25 修：原来一律说「最新形态是它」—— 对「灭盖→#4766 灭战神决」这种
        #     **外号指老形态**的情况就是说谎（该系最新是 #4947 不灭战魂，而 #4766 依然强势）。
        #     判据：拿这只精灵自己的名字再查一遍形态排序，首位是它才算"最新/最高形态"。
        alias_hit = self.alias_lookup(key)
        if alias_hit and alias_hit == pid:
            # ★ 判据用「系主名」= 名字里 `·` 之后那段（灭战神决·盖亚 → 盖亚）。
            #   用 pname 自己查永远只匹配自己 → 判据失效（第一版就这么错了）。
            _root = pname.split("·")[-1].split("・")[-1].strip() or pname
            _plain = self.find_pets_plain(_root, limit=4)
            _is_top = bool(_plain) and _plain[0][0] == pid
            if _is_top:
                view["alias_chain_hint"] = (
                    f"〔进化链提示〕玩家说的「{key}」属于这条进化链，"
                    f"最新形态是「{pname}」(#{pid})，以下按最新形态作答。"
                )
            else:
                _top_txt = ""
                if _plain and _plain[0][0] != pid:
                    _tp, _tn = _plain[0]
                    _top_txt = f"该系最新形态是「{_tn}」({_tp})；"
                view["alias_chain_hint"] = (
                    f"〔指代〕玩家说的「{key}」指的就是「{pname}」(#{pid})，"
                    f"**不是**该系最新形态 —— {_top_txt}这一只本身有独立实战价值，"
                    f"按它作答即可（要看最新形态请直接说名字）。"
                )

        # ② 外号备注（社区梗来历 / 多义候选）
        try:
            row = self._kb.execute(
                "select note from pet_alias where alias=?", (key,)
            ).fetchone()
        except Exception:
            row = None
        if row and row[0]:
            view["alias_note"] = f"〔外号备注〕{row[0]}"

        # ③ 同只的其他叫法
        try:
            others_alias = [a for a in (self.alias_of(pid) or []) if a != key]
        except Exception:
            others_alias = []
        view["aliases"] = self.alias_of(pid) or []
        if others_alias:
            view["other_aliases_hint"] = f"〔同只的其他叫法〕{'、'.join(others_alias[:8])}"

        # ④ 同名多形态：默认取种族和最高的，并点出「完全同名的是老形态」
        if len(hits) > 1:
            others = "、".join(f"{n}(#{i})" for i, n in hits[1:6])
            view["form_hint"] = (
                f"〔同名多形态〕「{key}」共匹配 {len(hits)} 个形态，"
                f"已按种族和最高取「{pname}」(#{pid})；其它候选：{others}"
                + ("…" if len(hits) > 6 else "")
            )
            exact = [(i, n) for i, n in hits if n == key]
            if exact and exact[0][0] != pid:
                view["exact_warn"] = (
                    f"〔注意〕名字完全同名的「{exact[0][1]}」是 #{exact[0][0]}"
                    f"（老形态，种族和较低），不是默认这个；"
                    f"PVP/配装语境一般用上面的最新形态。若玩家指的就是老的，"
                    f"用 pet {exact[0][1]} 或 ID 精确查。"
                )

        # ⑤ 种族值（含觉醒前后）
        both = self.pet_stats_both(pid) or {}
        view["stats"] = both.get("awakened") or both.get("base") or None
        view["stats_label_awakened"] = "awakened" in both
        if "awakened" in both and "base" in both:
            view["stats_base"] = both["base"]

        # ⑥ 魂印：多版本 + 羁绊强化 + 提到的专属效果
        marks = self.pet_soulmarks(pid) or []
        try:
            view["soulmark_forms"] = self.pet_soulmark_forms(pid) or []
        except Exception:
            view["soulmark_forms"] = []
        try:
            view["soulmark_bonus"] = self.pet_partner_upgrade(pid) or []
        except Exception:
            view["soulmark_bonus"] = []
        refs = []
        for m in marks:
            try:
                for eff in self.mentioned_effects(pid, m) or []:
                    refs.append({"name": eff.get("name"), "desc": eff.get("desc")})
            except Exception:
                pass
        view["soulmark_refs"] = refs

        # ⑦ 专属效果
        try:
            view["effects"] = self.pet_effects(pid) or []
        except Exception:
            view["effects"] = []
        # 去重（2026-11-06）：soulmark_refs 是「魂印文本里提到的专属名词」，
        # 而这些通常就是该精灵自己的专属名词 —— 两段会一字不差地重复显示。
        # 实例：SP 的「神魂之器」、柯尔霍德的「寂杀之魄/肃霜之禁」、神盖的 5 个「道」。
        _eff_names = {str(x.get("name")) for x in (view["effects"] or []) if x.get("name")}
        if _eff_names and view.get("soulmark_refs"):
            view["soulmark_refs"] = [
                x for x in view["soulmark_refs"]
                if str(x.get("name")) not in _eff_names
            ]

        # ⑧ 技能：全量 + 分组（详略交给呈现层）
        view["skills"] = self.pet_skills(pid, limit=40) or []
        try:
            view["skills_grouped"] = self.pet_skills_grouped(pid) or {}
        except Exception:
            view["skills_grouped"] = {}

        # ⑨ 图鉴 / 定型配招 / 玩家已确认规则
        view["intro"] = self.pet_intro(pid) or ""
        try:
            view["moveset"] = self.get_moveset(pid) or None
        except Exception:
            view["moveset"] = None
        try:
            view["pet_rules"] = self.facts_for_pet(pname) or []
        except Exception:
            view["pet_rules"] = []

        # ⑩ 数据不全警告（缺魂印/技能/属性之一 → 禁止编造细节）
        if (not marks) or (not view["skills"]) or (not view["types"]):
            view["sparse_warn"] = (
                "〔数据不全·回答纪律〕这只精灵本地库缺魂印/技能/属性之一，"
                "禁止编造具体数值、倍率、概率、判定顺序；"
                "只允许说「我库里对这只资料不全」，最多给一句方向性看法，"
                "并注明是个人看法、可能过时；需要细节就请玩家补充或确认。"
            )

        return view


    def _manual_pet_skills(self, pet_id: int, limit: int = 40) -> list[tuple]:
        """手册回退：LearnableMoves/ExtraMoves 给 ID，详情去 seerapi.skill 取。

        返回元组顺序与 pet_skills 里那条 SQL 完全一致，好让上层代码不用改。
        """
        mrow = self._manual_pet_row(pet_id)
        if not mrow:
            return []
        base_pairs = self._manual_move_ids(mrow[10]) if len(mrow) > 10 else []
        extra_pairs = self._manual_move_ids(mrow[11]) if len(mrow) > 11 else []
        # SpExtraMoves 不在 _manual_pet_row 的字段列表里（会打乱 New* 的索引），单独补一次。
        # 3311 就是靠这条才凑齐 31 个技能（29 + 1 + 1）。
        try:
            sp = self._manual_q(
                "pets", "select SpExtraMoves from pets where ID=? and isBook=1", (int(pet_id),)
            )
            if sp and sp[0][0]:
                extra_pairs += self._manual_move_ids(sp[0][0])
        except Exception:  # noqa: BLE001
            pass
        if not base_pairs and not extra_pairs:
            return []

        lv: dict[int, int] = {}
        fifth: set[int] = set()
        for sid, L in base_pairs:
            lv.setdefault(sid, L)
        for sid, L in extra_pairs:
            lv.setdefault(sid, L)
            fifth.add(sid)

        ids = list(lv.keys())[:150]
        ph = ",".join("?" * len(ids))
        rows = self._q(
            f"""select s.id, s.name, s.power, s.max_pp, s.accuracy, s.info,
                       e.name, s.priority, s.category_id
                from skill s
                left join element_type_combination e on e.id = s.type_id
                where s.id in ({ph})""",
            tuple(ids),
        )
        out = []
        for sid, name, power, pp, acc, info, type_name, priority, cat in rows:
            out.append(
                (name, power, pp, acc, info, type_name,
                 1 if sid in fifth else 0, priority, cat, lv.get(sid, 0))
            )
        # 与 pet_skills 的排序口径对齐：第五 → 属性技/先手 → 威力
        out.sort(key=lambda r: (-r[6], r[9] == 0, 0 if r[8] == 4 else (1 if (r[7] or 0) > 0 else 2),
                                -(r[7] or 0), -(r[1] or 0)))
        return out[:limit]


    def pet_skills(self, pet_id: int, limit: int = 40) -> list[dict[str, Any]]:
        """按「实战携带模板」排序：第五 → 先手 → 高威力攻击 → 属性技。

        ★ 为什么不能按威力排序（2026-11-02 踩过两次）：
          属性技威力恒为 0，按 `power desc` 会全部排到最末尾，再被 limit 截掉。
          而强化/免控/次免/吸血/弹控这些关键机制全在属性技里 ——
          柯尔霍德的「寒渊之殇」（弹控 + 下2回合攻击伤害额外+100%）就是这么被漏掉的，
          导致伤害被低估一倍以上。

        常规精灵的携带模板是「第五 + 两攻击 + 两属性」：
          两攻击 = 先手技能 + 高威力/功能性大招
          两属性 = 强化/免控/次免/吸血 的组合
        """
        # ① 手册优先（2026-11-06）：moves 是技能超集（27421 vs 27414），
        #    且 skills 列表来自 pets.LearnableMoves，与 seerapi.skillinpetorm 数量一致
        rows = self._manual_pet_skills(pet_id, limit)
        if not rows:
            # ② seerapi 回退
            rows = self._q(
                """select s.name, s.power, s.max_pp, s.accuracy, s.info, e.name,
                          l.is_fifth, s.priority, s.category_id, l.learning_level
                   from skillinpetorm l
                   join skill s on s.id=l.skill_id
                   left join element_type_combination e on e.id=s.type_id
                   where l.pet_id=?
                   order by
                     l.is_fifth desc,
                     l.learning_level=0 desc,
                     case when s.category_id=4 then 3
                          when s.priority>0 then 1
                          else 2 end,
                     s.priority desc,
                     s.power desc,
                     s.max_pp asc
                   limit ?""",
                (pet_id, limit),
            )
        return [
            {
                "name": r[0],
                "power": r[1],
                "pp": r[2],
                "accuracy": r[3],
                "info": (r[4] or "").strip(),
                # combination 表里双属性写作「远古 龙」，统一成「远古/龙」
                "type": (r[5] or "").replace(" ", "/").strip(),
                "fifth": bool(r[6]),
                "priority": r[7],
                "is_attr": (r[8] == 4),
                "level": r[9],  # 0 = 靠道具/兑换开启的后期补强技能
            }
            for r in rows
        ]


    # 技能词条的「固有 / 命中」标注藏在 analyze_info 的图标里（玩家确认，2026-10-28）：
    #   iconInherent = 固有（技能用出来就生效，不需要命中）
    #   iconHit      = 命中（必须命中才触发；被闪避/免伤/封属挡掉就不生效）
    #   iconComp     = 补充说明（条件类，如「对手处于能力提升状态时先制额外+1」）
    _EFFECT_LABELS = (
        ("iconInherent", "固有"),
        ("iconComp", "补充"),
        ("iconHit", "命中"),
    )


    @classmethod
    def _effect_label(cls, analyze_info: str) -> str:
        """从 analyze_info 的图标判断这条效果是固有还是命中。"""
        head = str(analyze_info or "")[:160]
        for key, label in cls._EFFECT_LABELS:
            if key in head:
                return label
        return ""


    def skill_effects(self, skill_id: int) -> list[str]:
        """技能效果原文（含具体数值），每条前面标〔固有〕或〔命中〕。

        注意：skill.info 有时是叙事化的模糊描述（"全属性都提升了"），
        真正的数值在 skill_effect_in_use.info 里（"全属性+1…"），必须走这张表。
        固有/命中的判定看 analyze_info 里的 sprite 图标，不要靠文案猜。
        """
        rows = self._q(
            """select u.info, u.analyze_info from skilleffectlink l
               join skill_effect_in_use u on u.id = l.effect_in_use_id
               where l.skill_id = ? order by l.effect_in_use_id""",
            (skill_id,),
        )
        out: list[str] = []
        for text, ai in rows:
            text = (text or "").strip()
            if not text:
                continue
            label = self._effect_label(ai)
            item = f"〔{label}〕{text}" if label else text
            if item not in out:
                out.append(item)
        return out


    def skill_effects_map(self, skill_ids: list[int]) -> dict[int, list[str]]:
        """一次查完多个技能的效果，避免逐个技能开连接。"""
        ids = [int(x) for x in skill_ids if x]
        if not ids:
            return {}
        marks = ",".join("?" for _ in ids)
        rows = self._q(
            f"""select l.skill_id, u.info, u.analyze_info from skilleffectlink l
                join skill_effect_in_use u on u.id = l.effect_in_use_id
                where l.skill_id in ({marks}) order by l.skill_id, l.effect_in_use_id""",
            tuple(ids),
        )
        out: dict[int, list[str]] = {}
        for sid, info, ai in rows:
            text = (info or "").strip()
            if not text:
                continue
            label = self._effect_label(ai)
            item = f"〔{label}〕{text}" if label else text
            if item not in out.setdefault(sid, []):
                out[sid].append(item)
        return out


    def skill_detail(self, skill_id: int) -> dict[str, Any]:
        row = self._q(
            "select name, power, max_pp, accuracy, info, priority from skill where id=?", (skill_id,)
        )
        if not row:
            return {}
        r = row[0]
        return {
            "name": r[0],
            "power": r[1] or 0,
            "pp": r[2],
            "accuracy": r[3],
            "info": (r[4] or "").strip(),
            "priority": r[5],
            "effects": self.skill_effects(skill_id),
        }


    def pet_skills_grouped(self, pet_id: int) -> dict[str, list[dict[str, Any]]]:
        """按「配招习惯」分组，而不是按威力排序。

        赛尔号的实际规则：
        * 第五技能新旧只能带一个，一般都带**新**第五（有 advance_id 的那条）；
        * 本次进阶新增的技能（advance_id 非空）优先；
        * 其余技能看需求（控制/续航/先制），威力不是排序依据。
        """
        rows = self._q(
            """select s.id, s.name, s.power, s.advance_id, l.is_fifth, l.is_advanced,
                      s.info, l.learning_level, s.max_pp, s.priority, s.category_id,
                      (select count(distinct x.pet_id) from skillinpetorm x
                       where x.skill_id = s.id) as owners
               from skillinpetorm l join skill s on s.id=l.skill_id
               where l.pet_id=?""",
            (pet_id,),
        )
        def item(r):
            return {
                "id": r[0], "name": r[1], "power": r[2] or 0, "advance": r[3],
                "fifth": bool(r[4]), "advanced": bool(r[5]),
                "info": (r[6] or "").strip(), "level": r[7] or 0,
                "pp": r[8],
                # ★ 2026-11-05：必须带 priority，否则 LLM 看不出哪条是先手。
                #   实例：克雷弗德的「协议I·激」先制+3、威力90，因为 info 为空
                #   且输出不带 priority，被当成普通技能，bot 答成「就协议II·限一个先手」。
                "priority": r[9] or 0,
                # ★ category_id: 1=物理攻击 2=特殊攻击 4=属性技能
                #   判断「是不是攻击技能」必须用它，不能用 power>0——
                #   变威力技能（如沧岚某些技能）power 显示为 0，但确实是攻击技能。
                "category_id": r[10] or 0,
                # ★ 2026-11-06：owner 数 —— 1 = 独占（该精灵专属），>1 = 系列共用。
                #   玩家规则「只看独占技能组」：骁勇战魂/斗气护体这种英卡洛斯系列
                #   共用的技能（3 只都有）不该当候补，会误导配招。
                "owners": r[11] or 1,
            }

        effects_map = self.skill_effects_map([r[0] for r in rows])
        items = []
        for r in rows:
            it = item(r)
            it["effects"] = effects_map.get(r[0], [])
            items.append(it)
        fifths = [x for x in items if x["fifth"]]
        # 新第五：有 advance_id 的优先 → 学级高（后出的/觉醒后）→ 技能 id 大
        #
        # ★ 2026-11-08 补 level（阴灵魂姬踩出来的）：
        #   她有三条 is_fifth=1，学级不同：
        #     冥·十刀弑魂 #31391 学级76  ← 手册 ExtraMoves，真正要带的
        #     瑰·极天阴谕 #38462 学级71  ← 手册 ShowExtraMoves，转化产物
        #     瑰·伏心命朽 #38463 学级71  ← 同上
        #   原来只按 (advance, id) 排序 → id 最大的 38463 胜出，
        #   bot 于是推荐「瑰·伏心命朽」这个玩家根本带不了的转化产物，
        #   而 CLI（走手册 ExtraMoves）显示的是「冥·十刀弑魂」—— 两边打架。
        #   加上 level 后 76 > 71，十刀弑魂正确胜出。
        fifths.sort(key=lambda x: (1 if x["advance"] else 0, x["level"], x["id"]), reverse=True)
        new_fifth = fifths[0] if fifths else None
        old_fifth = fifths[1:] if len(fifths) > 1 else []

        new_skills = [x for x in items if not x["fifth"] and x["advance"]]
        rest = [x for x in items if not x["fifth"] and not x["advance"]]
        # ★ Lv0 技能单独拆出来（2026-11-03）
        #   Lv0 = 靠道具/兑换开启的，不是升级学的，基本都是后期补强
        #   （王·联盟审判 威350、魔·黑天暗罚 威350、零时诳语 改魂印…）
        #   这些技能如果混在 legacy 里按等级倒序排，永远沉在列表最末尾，注意不到。
        #
        # ★ 2026-11-06 修正：Lv0 必须**不看 advance**，从全部技能里取。
        #   原写法 lv0 = [x for x in rest ...] 只从「无 advance」里取，
        #   导致「觉醒给的 Lv0 技能」全被分进 new_skills，lv0 组永远是空的。
        #   实例：圣光莫妮卡 #3711 觉醒给的新先手/新属性/新大招全是
        #   Lv0+进阶（万籁悦性 威90 / 繁嚣此寂 / 王·鸾歌余音 威150），
        #   圣光格劳瑞 #4004 同理（神驰万钧 威85 / 辉荣不泯 / 王·天冕奉世）。
        #   觉醒的规律就是「新第五 + 新先手 + 新属性 + 新大招，替换 4 个，
        #   旧技能只留一个可选」，这些新技能几乎都是 Lv0 或第五。
        lv0 = [x for x in items if not x["fifth"] and x["level"] == 0]
        lv0_ids = {x["id"] for x in lv0}
        new_skills = [x for x in new_skills if x["id"] not in lv0_ids]
        legacy = [x for x in rest if x["level"] != 0]
        # 旧技能按学习等级倒序（越晚学越常用），不按威力
        legacy.sort(key=lambda x: (-x["level"], -x["id"]))
        # Lv0 也按 id 倒序（后出的补强优先）
        lv0.sort(key=lambda x: -x["id"])
        return {
            "fifth_new": [new_fifth] if new_fifth else [],
            "fifth_old": old_fifth,
            "new_skills": new_skills,
            "lv0": lv0,
            "legacy": legacy,
        }


    # ---- 赛尔专门词自动注释 -------------------------------------------------
    # 魂印/技能原文里大量使用「之后/然后/以/未触发/达到/首次/当回合…」这类词，
    # 它们的赛尔语义与日常中文差别很大（例：之后=持续存在而非「接下来」；
    # 然后=无因果独立结算；以=因果关联，前不成立则后不执行）。模型若按日常
    # 语感读，结论会反。这里在返回原文时把命中的词连同官方解释一起给出。
    #: 原文里值得提示的术语只这三类（4 语法 / 5 时点 / 6 通用效果）。
    #  ★ 2026-11-25：名字从 _EFFECTDES_KINDS 取，不再手写一遍 ——
    #    原来这里 6 叫「通用效果」、_EFFECTDES_KINDS 里叫「规则名词」，
    #    同一个 kind 空间两套名字，bot 说一种、文档说另一种（坑 25）。
    #    ★ 注意：**类体内不能用推导式引用类变量**（`{k: _EFFECTDES_KINDS[k] for k in ...}`
    #      会 NameError —— 推导式有自己的作用域，看不到类作用域），所以这里逐个写。
    _ANNOTATE_KINDS = {4: GlossaryAliasMixin._EFFECTDES_KINDS[4],
                       5: GlossaryAliasMixin._EFFECTDES_KINDS[5],
                       6: GlossaryAliasMixin._EFFECTDES_KINDS[6]}


    # 仅这些词值得提示（避免把「己方」「吸取」这类不易误解的词也堆进来）
    _ANNOTATE_WATCH = (
        # 多字词：语义与日常中文差得远，且不会误匹配
        "之后", "然后", "执行", "未触发", "达到", "当回合", "首次", "保留",
        "改变", "反馈", "视为", "响应", "同时", "依次", "额外行动",
        "战斗阶段结束时", "回合结束后", "回合开始时", "受到攻击后",
        "被击败", "击败", "登场时", "致死伤害", "致死攻击伤害",
        "秒杀", "本系加成", "放逐", "支援", "危机感", "转化", "先制",
        "必定命中", "回合类效果", "致死伤害",
        # 注意：不含「固定伤害/百分比伤害/真实伤害」——这三个词义自明，
        # 解释它们只会把输出撑长（实测每条白占约 40 字）。
    )


    # 单字词（以/起/承/转/合）极易被子串误命中（「合」会撞到「回合结束后」），
    # 因此不进自动注释，只在文末给一句总提醒。
    _ANNOTATE_HINT = (
        "【读法提醒】赛尔语法里「之后」＝从该时点起持续存在（未说明结束则持续到下场），"
        "**不是「接下来」**；「然后」＝与前文同一时点、**无因果**独立结算，"
        "前文成败不影响后文；而「**以**」是**因果关联词**——前文未触发则后文也不执行。"
        "「首次」默认指**每场战斗**首次，不是每回合。原文若含这些词且结论关键，"
        "先 glossary_search 查词条再下判断。"
    )


    def annotate_terms(self, text: str, max_n: int = 10) -> list[str]:
        """扫描原文，返回命中的赛尔专门词解释（语法/时点/通用效果）。"""
        if not text:
            return []
        out: list[str] = []
        seen: set[str] = set()
        for w in self._ANNOTATE_WATCH:
            if w in seen or w not in text:
                continue
            row = None
            for kind in (4, 5, 6):
                try:
                    row = self._q(
                        "select name, desc from glossary_entry where name=? and kind=? limit 1",
                        (w, kind),
                    )
                except Exception:
                    row = None
                if row:
                    break
            if not row:
                continue
            seen.add(w)
            label = self._ANNOTATE_KINDS.get(kind, "术语")
            desc = (row[0][1] or "").strip().replace("\n", " ")
            if len(desc) > 150:
                desc = desc[:150] + "…"
            out.append(f"·【{row[0][0]}】({label}) {desc}")
            if len(out) >= max_n:
                break
        # 白名单只覆盖常见词；再扫一遍全量词条补漏（按名字长度降序，长词优先，
        # 避免「之后」这种短词把「之后的效果」吃掉）。只取语法/时点/通用名词三类。
        if len(out) < max_n:
            try:
                extra = self.glossary_terms_in(
                    text, min_len=2, max_n=max_n * 3, only_kinds={4, 5, 6}
                )
            except Exception:
                extra = []
            for it in extra:
                nm = str(it.get("name") or "")
                if not nm or nm in seen:
                    continue
                seen.add(nm)
                desc = str(it.get("desc") or "").strip().replace("\n", " ")
                if len(desc) > 150:
                    desc = desc[:150] + "…"
                out.append(f"·【{nm}】({self._ANNOTATE_KINDS.get(it.get('kind'), '术语')}) {desc}")
                if len(out) >= max_n:
                    break
        out.append(self._ANNOTATE_HINT)
        return out


    # ---- 功能标签：按精灵查覆盖 / 按标签查精灵内 ---------------------------------
    def _pet_skill_ids(self, pet_name: str) -> tuple[int, str, list[int]]:
        """解析精灵名 → (pet_id, 正式名, skill_id 列表)。找不到返回 (0, "", [])。"""
        hits = self.find_pets(pet_name, 1)
        if not hits:
            return 0, "", []
        pid, pname = hits[0]
        try:
            rows = self._q("select skill_id from skillinpetorm where pet_id=?", (pid,))
        except Exception:
            rows = []
        return pid, pname, [int(r[0]) for r in rows]


    def _pet_soulmark_ids(self, pid: int) -> list[int]:
        try:
            rows = self._q("select soulmark_id from petsoulmarklink where pet_id=?", (pid,))
        except Exception:
            return []
        return [int(r[0]) for r in rows]


    # ────────────────────────────────────────────────────────────
    # 语义层：tag_view —— 功能标签的唯一判定源
    #
    # bot 的 seer_tag 支持三种模式（全库反查 / 精灵覆盖 / 精灵×标签），
    # CLI 的 cmd_tags 只有「精灵覆盖」一种。现在统一到 tag_view，
    # CLI 补上另外两种，两边的模式判定和空结果提示都只在这里写一次。
    # ────────────────────────────────────────────────────────────
    def tag_view(self, tag: str = "", pet: str = "") -> dict[str, Any]:
        """功能标签的语义层。

        mode:
          "intersect"  pet + tag  → 这只精灵身上带该标签的技能/魂印
          "coverage"   pet 只有    → 精灵的功能覆盖总览（含空白项）
          "reverse"    tag 只有    → 全库反查
          "none"       都没有      → 返回可用标签提示

        判定字段：empty_hint（任何空结果/用法提示）、missing（精灵的空白标签项）
        """
        tg = str(tag or "").strip()
        pt = str(pet or "").strip()
        view: dict = {
            "mode": "none",
            "tag": tg,
            "pet": pt,
            "pname": None, "pid": None,
            "rows": [],
            "coverage": None,
            "total": 0,
            "empty_hint": None,
            "missing": [],
        }

        # ③ 精灵 × 标签
        if pt and tg:
            view["mode"] = "intersect"
            try:
                pname, rows = self.tag_in_pet(tg, pt)
            except Exception:
                pname, rows = None, []
            if not pname:
                view["empty_hint"] = f"未收录精灵「{pt}」。"
                return view
            view["pname"] = pname
            view["rows"] = [{"kind": k, "name": n} for k, n in (rows or [])]
            if not view["rows"]:
                view["empty_hint"] = f"【{pname}】没有带「{tg}」标签的技能或魂印。"
            return view

        # ② 只给精灵：功能覆盖
        if pt:
            view["mode"] = "coverage"
            try:
                cov = self.tag_coverage(pt)
            except Exception:
                cov = None
            if not cov:
                view["empty_hint"] = f"未收录精灵「{pt}」。"
                return view
            view["pname"] = cov.get("pet")
            view["pid"] = cov.get("id")
            view["coverage"] = cov
            view["missing"] = list(cov.get("missing") or [])
            if not (cov.get("skills") or cov.get("soulmarks")):
                view["empty_hint"] = "这只精灵的技能/魂印在 tags 表里没有标签记录。"
            return view

        # ① 只给标签：全库反查
        if tg:
            view["mode"] = "reverse"
            try:
                total, rows = self.tag_search(tg, 15)
            except Exception:
                total, rows = 0, []
            view["total"] = int(total or 0)
            view["rows"] = [{"kind": k, "name": n, "extra": x} for k, n, *rest in
                            [(r[0], r[1], r[2] if len(r) > 2 else None) for r in (rows or [])]
                            for x in [rest[0] if rest else None]]
            if not view["total"]:
                try:
                    common = "、".join(t for t, _ in self.tag_stats()[:10])
                except Exception:
                    common = ""
                view["empty_hint"] = f"没有标签「{tg}」。常用标签：{common}"
            return view

        # 都没有
        try:
            common = "、".join(t for t, _ in self.tag_stats()[:12])
        except Exception:
            common = ""
        view["empty_hint"] = (
            f"请给 tag 或 pet。常用标签：{common}；也可以只给 pet 查它的功能覆盖。"
        )
        return view


    def tag_coverage(self, pet_name: str) -> dict[str, Any] | None:
        """某精灵技能池＋魂印的功能标签覆盖。

        返回 {"pet": 名称, "id": pid, "skills": {tag: [技能名…]}, "soulmarks": {tag: [魂印#id…]},
              "missing": [19 种标签里完全没覆盖的]}
        这是配招/定位分析最快的入口：一眼看出这只精灵在哪些功能上有覆盖、哪项是空白。
        """
        pid, pname, sids = self._pet_skill_ids(pet_name)
        if not pid:
            return None
        out: dict[str, Any] = {"pet": pname, "id": pid, "skills": {}, "soulmarks": {}}
        if sids:
            q = ",".join("?" * len(sids))
            try:
                for tag, nm in self._kb.execute(
                    f"select tag, name from tags where kind='skill' and ref_id in ({q})", sids
                ):
                    out["skills"].setdefault(str(tag), []).append(str(nm or ""))
            except Exception:
                pass
        smids = self._pet_soulmark_ids(pid)
        if smids:
            q = ",".join("?" * len(smids))
            try:
                for tag, ref in self._kb.execute(
                    f"select tag, ref_id from tags where kind='soulmark' and ref_id in ({q})", smids
                ):
                    out["soulmarks"].setdefault(str(tag), []).append(f"魂印#{ref}")
            except Exception:
                pass
        try:
            all_tags = [t for t, _ in self.tag_stats()]
        except Exception:
            all_tags = []
        out["missing"] = [t for t in all_tags if t not in out["skills"] and t not in out["soulmarks"]]
        return out


    def tag_in_pet(self, tag: str, pet_name: str, limit: int = 30):
        """某精灵身上带指定标签的技能/魂印。返回 (精灵名, [(kind, name)])。"""
        pid, pname, sids = self._pet_skill_ids(pet_name)
        if not pid:
            return "", []
        rows: list[tuple[str, str]] = []
        if sids:
            q = ",".join("?" * len(sids))
            try:
                for nm in self._kb.execute(
                    f"select name from tags where kind='skill' and tag like ? and ref_id in ({q})",
                    [f"%{tag}%"] + sids,
                ):
                    rows.append(("技能", str(nm[0] or "")))
            except Exception:
                pass
        smids = self._pet_soulmark_ids(pid)
        if smids:
            q = ",".join("?" * len(smids))
            try:
                for ref in self._kb.execute(
                    f"select ref_id from tags where kind='soulmark' and tag like ? and ref_id in ({q})",
                    [f"%{tag}%"] + smids,
                ):
                    rows.append(("魂印", f"魂印#{ref[0]}"))
            except Exception:
                pass
        return pname, rows[:limit]


    # ---- 精灵王识别 ---------------------------------------------------------
    # 判据（玩家口径，2026-10-29）：
    #   **主判据 = 第五技能是否带「攻击时造成的伤害不会出现微弱（克制关系为微弱时都变成普通）」**
    #   有 → 就是精灵王；没有 → 不是。
    #   **辅助 = 本名是否在 king_roster（已核定的 63 条名册）里**，用来给出身份
    #   （原生王 / 继承者 / 合体）以及提示"该属性有几支血脉"。
    # 特例：**普通系**对全属性都是 ×1.0、本来就没有微弱，策划会删掉这条效果
    #   （例：欧德奈瑞#3340 带、非凡·欧德内里#3807 不带），所以普通系只能靠名册确认。
    KING_STRONG = ("不会出现微弱", "克制关系为微弱时都变成普通")


    KING_EFFECT_ID = 760   # 权威代码：skill_effect_type.id=760 ＝「攻击时造成的伤害不会出现微弱」


    def _fifth_has_no_weak(self, pet_id: int) -> tuple[bool, str]:
        """第五技能是否带「伤害不会出现微弱」。返回 (是否, 技能名)。"""
        try:
            rows = self._q(
                "select s.id, s.name from skillinpetorm l"
                " join skill s on s.id=l.skill_id where l.pet_id=? and l.is_fifth=1",
                (pet_id,),
            )
        except Exception:
            return False, ""
        for sid, sname in rows:
            try:
                effs = self._q(
                    "select u.info from skilleffectlink k"
                    " join skill_effect_in_use u on u.id=k.effect_in_use_id where k.skill_id=?",
                    (sid,),
                )
            except Exception:
                continue
            if any(any(w in str(e[0] or "") for w in self.KING_STRONG) for e in effs):
                return True, str(sname or "")
        return False, ""


    def king_status(self, pet_id: int) -> dict[str, Any]:
        """判断是否精灵王。主判据看第五的「不微弱」，名册只用来确认身份。

        返回 {"is_king", "role", "why", "known", "types"}
          known=True 表示本名已在 king_roster（身份已核定）。
        """
        out: dict[str, Any] = {"is_king": False, "role": "", "why": [], "known": False, "types": []}
        try:
            out["types"] = list(self.pet_types(pet_id) or [])
        except Exception:
            pass
        strong, sname = self._fifth_has_no_weak(pet_id)
        role = ""
        try:
            row = self._kb.execute(
                "select role, note from king_roster where pet_id=?", (pet_id,)
            ).fetchone()
            if row:
                role = str(row[0] or "")
                out["known"] = True
        except Exception:
            pass

        if role:
            out["role"] = role
        if strong:
            out["is_king"] = True
            out["why"].append(f"第五「{sname}」带「伤害不会出现微弱」")
        is_normal = any(t == "普通" for t in out["types"])
        if out["is_king"]:
            if not role:
                out["role"] = "精灵王系（新形态·名册未收录，血脉待确认）"
                out["why"].append("→ 判据成立但名册没有，属新出现的精灵王，可告知玩家并建议补录")
            return out
        if role:
            # 名册有但第五没这条：普通系特例或该形态数据缺失
            out["is_king"] = True
            out["why"].append(
                "名册已核定，但第五未带「不微弱」"
                + ("（普通系特例：本身无微弱关系，策划会删）" if is_normal else "（该形态可能数据缺失）")
            )
            return out
        out["why"].append("第五不带「伤害不会出现微弱」，名册也没有 → 不是精灵王")
        if is_normal:
            out["why"].append("（普通系注意：不能只靠「不微弱」判断，需查名册）")
        return out


    # ---- 术语自动识别：从文本里找出官方词条（不依赖模型自觉） ----------------
    _KIND_LABEL = {
        1: "专属名词·归一化描述（范围/主体可能与具体魂印原文有出入，判某只精灵时以魂印原文为准）",
        2: "异常状态",
        3: "伤害类型",
        4: "语法定义",
        5: "时点定义",
        6: "官方通用效果名词",
    }


    _GLOSSARY_SKIP = {"待补"}


    def glossary_terms_in(self, text: str, *, min_len: int = 2,
                          max_n: int = 8, only_kinds=None) -> list[dict]:
        """扫描一段文本，返回其中出现的官方词条定义。

        - **跳过单字词条**（刻/辛/幕/烛/以/组/起/承/转/合 等，子串误匹配极严重）
        - **跳过占位词条**「待补」
        - 按名字长度降序匹配，避免短词先吃掉长词
        - only_kinds: 只保留这些 kind（如 {4,5,6} 只看语法/时点/通用名词）
        """
        txt = str(text or "")
        if not txt:
            return []
        try:
            rows = self._q(
                "select id,name,desc,kind from glossary_entry "
                "where length(name)>=? order by length(name) desc",
                (int(min_len),),
            )
        except Exception:
            return []
        out: list[dict] = []
        used: set[str] = set()
        for gid, name, desc, kind in rows:
            name = str(name or "")
            if not name or name in self._GLOSSARY_SKIP or name in used:
                continue
            if only_kinds is not None and kind not in only_kinds:
                continue
            if name not in txt:
                continue
            used.add(name)
            out.append({
                "id": gid, "name": name, "kind": kind,
                "kind_label": self._KIND_LABEL.get(kind, f"kind{kind}"),
                "desc": str(desc or ""),
            })
            if len(out) >= max_n:
                break
        return out


    def term_hits(self, text: str, max_n: int = 4) -> list[dict[str, Any]]:
        """文本里出现的基础术语 → [{name, desc, src}]。

        ★ 2026-11-04 重建：main.py 的 enforce_local_source 一直在调
          `self.kb.term_hits(msg, 4)`，但这个方法从来没被定义过
          （全仓库 + 100 多个备份都搜不到 `def term_hits`）。
          因为外层 try 只 catch + logger.debug，异常被完全吞掉，
          结果从这一行往后的所有注入（基础概念、精灵王判定、
          以及整段「数据源纪律」40 多行）**全部静默失效**。

        这里基于 glossary_terms_in 实现：它已经做了单字跳过、占位跳过、
        长词优先匹配，直接复用即可。src 用词条类别标注来源。
        """
        try:
            terms = self.glossary_terms_in(str(text or ""), max_n=max_n)
        except Exception:
            return []
        out: list[dict[str, Any]] = []
        for t in terms or []:
            name = str(t.get("name") or "").strip()
            if not name:
                continue
            out.append({
                "name": name,
                "desc": str(t.get("desc") or "").strip(),
                "src": str(t.get("kind_label") or "官方词条"),
            })
        return out


    def skill_type_name(self, type_id) -> str:
        """技能属性名：手册 skillTypes → element_type_combination → element_type。

        注意：skill.type_id 引用的是 **element_type_combination**（139 条，含双属性），
        不是 element_type（26 条单属性）。早前误 join element_type，
        导致约 32% 的技能查不到属性、前端显示「未知」。
        """
        if type_id is None:
            return ""
        try:
            tid = int(type_id)
        except (TypeError, ValueError):
            return ""
        rows = self._manual_q("skillTypes", "select cn, is_dou from skillTypes where id=?", (tid,))
        if rows and rows[0][0]:
            return str(rows[0][0]).replace(" ", "/").strip()
        rows = self._q("select name from element_type_combination where id=?", (tid,))
        if rows and rows[0][0]:
            return str(rows[0][0]).replace(" ", "/").strip()
        rows = self._q("select name from element_type where id=?", (tid,))
        return str(rows[0][0]) if rows else ""


    # ────────────────────────────────────────────────────────────
    # 语义层：skill_view —— 技能详情的唯一判定源
    #
    # 两边原来的差异：
    #   · bot 显示攻击次数(atk_num)、暴击率(crit_rate)，CLI 没有
    #   · CLI 有「这是精灵不是技能」的引导，bot 没有（它只报未收录）
    #   · bot 另外还会叠玩家规则/术语标注/词条块（那是 bot 的增强层，留在呈现层）
    # 判定（尤其是「查不到时该说什么」）统一到这里。
    # ────────────────────────────────────────────────────────────
    @staticmethod
    def _extract_combo_hint(effects: list, info: str = "") -> dict[str, Any] | None:
        """从技能效果里抽连击信息。

        为什么需要：连击技能的次数经常带修正，直接用裸数字会错。
        实例（冰王·凝寒止喧）：「连续攻击对手90次，对手每有50点肃霜之禁额外攻击10次，
        自身处于能力提升状态时效果翻倍」——
        按 90 算 vs 按 180 算差一倍，而 90 就写在句首，最容易被直接抄用。

        返回：
          base     句首那个裸次数（如 90）
          fixed    是否「固定次数无修正」（true 时可直接用 base）
          text     相关原文（让人看修正条件）
          warn     提示语（有修正时必须渲染）
        """
        texts = [str(x) for x in (effects or []) if x]
        if info:
            texts.append(str(info))
        found = None
        pat = re.compile(
            r"(连续攻击[^0-9]{0,6}\d+\s*次|\d+\s*[~～\-]\s*\d+\s*次攻击|做\s*\d+\s*次攻击|攻击\s*\d+\s*次)"
        )
        for t in texts:
            m = pat.search(t)
            if m:
                found = t
                break
        if not found:
            return None

        nums = re.findall(r"\d+", found)
        base = int(nums[0]) if nums else None
        # 是否带修正：出现「额外」「翻倍」「每有」「提升状态」「能力」这类
        mods = [w for w in ("额外", "翻倍", "每有", "每层", "提升状态", "能力下降", "视为") if w in found]
        fixed = (not mods) and ("~" not in found and "～" not in found and "-" not in found[:40])
        return {
            "base": base,
            "fixed": fixed,
            "text": found[:160],
            "warn": None if fixed else (
                f"连击次数带修正（{'、'.join(mods) or '区间'}），**不能直接用 {base}**。"
                "要按场景代入：额外攻击/每 N 点加几次/强化时翻倍都要算进去。"
            ),
        }


    def skill_referenced(self, skill_name: str) -> list[dict]:
        """该技能「引用」到的其他技能（复合技能展开）。

        2026-11-06 加。赛尔有一类技能的效果是「拥有别的技能的效果」，形如：

        A 列表式 —— 明确列出技能名
           #神诏之诀别「每获得1层神途之熠，此技能拥有辟邪斩、圣世锋芒斩、
             神圣领域、诛魔杀阵、光辉审判、王凌盛世、神诏之救赎中前1个技能的效果」
        B 动态式 —— 只写机制名，要自己找来源
           #超越式·变革律「此技能拥有本次在场期间自身生效过的所有构造效果」
             构造来自 协议I·激 / II·限 / III·维 / IV·解

        不做这步的话，模型只能看到一句「拥有 A、B、C 中前 N 个」，然后要去
        逐个调 seer_skill —— 7 个技能就是 7 次调用，实测极易漏查或只答前半句。
        """
        name = (skill_name or "").strip()
        if not name:
            return []
        r = self._q("select id from skill where name=? limit 1", (name,))
        if not r:
            return []
        skill_id = int(r[0][0])

        # 该技能的全部效果文本（引用清单就写在里面）
        # ⚠️ 不要把技能名自己放进来：「光辉审判」的名字里含「审判」，
        #    放进去会把自己引用成「审判」（实测误伤）。
        texts: list[str] = []
        try:
            for row in self._q(
                """select se.info from skilleffectlink l
                   join skill_effect_in_use se on se.id = l.effect_in_use_id
                   where l.skill_id = ?""",
                (skill_id,),
            ):
                if row[0]:
                    texts.append(str(row[0]))
        except sqlite3.Error:
            pass
        blob = " ".join(texts)

        # 拥有该技能的精灵（引用只在这些精灵自己的技能表里找，范围小、误判低）
        pet_ids = [
            int(x[0]) for x in self._q(
                "select distinct pet_id from skillinpetorm where skill_id=?", (skill_id,)
            )
        ]
        if not pet_ids:
            return []
        ph = ",".join("?" * len(pet_ids))
        rows = self._q(
            f"""select distinct s.id, s.name, s.power, s.priority, s.category_id, s.info
                from skillinpetorm l join skill s on s.id = l.skill_id
                where l.pet_id in ({ph}) and s.id != ?""",
            tuple(pet_ids) + (skill_id,),
        )

        out: list[dict] = []
        seen: set[str] = set()

        # A：技能名直接出现在效果文本里
        # ⚠️ 中文没有词边界，短名会被长名带中：
        #    「光辉审判」里的「审判」→ 把「审判」也当成被引用技能（实测误伤）。
        #    所以先收集全部命中，再把「被更长命中名包含」的短名剔掉。
        a_hits: list[tuple] = []
        for sid, sname, power, prio, cat, sinfo in rows:
            if not sname or len(sname) < 2:
                continue
            if sname in blob:
                a_hits.append((sid, sname, power, prio, cat))
        hit_names = [h[1] for h in a_hits]
        for sid, sname, power, prio, cat in a_hits:
            if sname in seen:
                continue
            if any(sname != other and sname in other for other in hit_names):
                continue          # 是别的更长技能名的子串，跳过
            seen.add(sname)
            out.append({
                "id": sid, "name": sname, "power": power,
                "priority": prio, "category_id": cat, "via": "按名",
            })

        # B：动态式「构造效果」—— 找同精灵里带「构造」的技能效果
        if "构造" in blob:
            for sid, sname, power, prio, cat, sinfo in rows:
                if not sname or sname in seen:
                    continue
                etext = str(sinfo or "")
                if "构造" not in etext:
                    try:
                        eff = self._q(
                            """select se.info from skilleffectlink l
                               join skill_effect_in_use se on se.id = l.effect_in_use_id
                               where l.skill_id = ?""",
                            (sid,),
                        )
                        etext = " ".join(str(x[0]) for x in eff if x[0])
                    except sqlite3.Error:
                        etext = ""
                if "构造" in etext:
                    seen.add(sname)
                    out.append({
                        "id": sid, "name": sname, "power": power,
                        "priority": prio, "category_id": cat, "via": "构造",
                    })
        return out


    def skill_view(self, name: str) -> dict[str, Any]:
        """技能详情的语义层。

        判定字段：empty_hint（查不到时的提示，会区分「其实是精灵名」这种情况）
        """
        info = self.skill_info(name) or {}
        view: dict = {
            "found": bool(info),
            "name": info.get("name"),
            "power": info.get("power"),
            "category": ({1: "物理", 2: "特殊", 4: "属性"}
                         .get(info.get("category_id")) or info.get("skill_type") or "?"),
            "type": info.get("type") or "?",
            "pp": info.get("pp"),
            "accuracy": info.get("accuracy"),
            "priority": info.get("priority", 0),
            "must_hit": bool(info.get("must_hit")),
            "atk_num": info.get("atk_num"),
            "crit_rate": info.get("crit_rate"),
            "effects": list(info.get("effects") or []),
            "info": info.get("info") or "",
            "referenced": [],
            "empty_hint": None,
            "combo_hint": None,
        }
        if view["found"]:
            view["combo_hint"] = self._extract_combo_hint(
                (view.get("effects") or []), view.get("info") or ""
            )
            # 复合技能：把「拥有别的技能的效果」那批技能挖出来一起给
            try:
                view["referenced"] = self.skill_referenced(name)
            except Exception:  # noqa: BLE001
                view["referenced"] = []
            return view

        # 查不到：区分「其实是精灵名」和「根本没有」
        try:
            hits = self.find_pets(name, limit=3)
        except Exception:
            hits = []
        if hits:
            view["empty_hint"] = (
                f"「{name}」是精灵不是技能。要看它的资料用：pet {hits[0][1]}"
            )
        else:
            view["empty_hint"] = (
                f"未收录技能「{name}」。可向玩家确认技能全名后再查，"
                "或先把效果记进规则库。"
            )
        return view


    def skill_info(self, name: str, pet_id: int | None = None) -> dict[str, Any] | None:
        """按技能名查详情。

        ★ 2026-11-06 修重名 bug：传入 pet_id 时按「该精灵拥有的那个同名技能」精确查。
        原来只按名字查 + order by power desc limit 1，遇到重名会认错：
          「虚妄幻境」有 3 个 —— #23973(幻世帝天)、#26274(艾夏拉)、#31786(魔钰 威85)
          爱夏拉的那个是 #26274（弹控+受击睡眠+闪避，威力0），
          但按威力排序会固定取到魔钰那个 85 威力的版本，
          导致把「弹控」说成「吸强化+免疫1次异常」，配招判断全错。
        """
        base_cols = """select s.name, s.power, s.max_pp, s.accuracy, s.info, e.name, s.priority, s.id,
                      s.crit_rate, s.atk_num, s.must_hit, s.category_id, s.type_id"""
        nm = (name or "").strip()
        rows = []
        if pet_id:
            rows = self._q(
                base_cols
                + """ from skillinpetorm l join skill s on s.id=l.skill_id
                      left join element_type_combination e on e.id=s.type_id
                      where l.pet_id=? and s.name=? limit 1""",
                (pet_id, nm),
            )
        if not rows:
            rows = self._q(
                base_cols
                + """ from skill s left join element_type_combination e on e.id=s.type_id
                      where s.name=? order by s.power desc limit 1""",
                (nm,),
            )
        if not rows:
            rows = self._q(
                base_cols
                + """ from skill s left join element_type_combination e on e.id=s.type_id
                      where s.name like ? order by s.power desc limit 1""",
                (f"%{nm}%",),
            )
        if not rows:
            return None
        r = rows[0]
        return {
            "name": r[0],
            "power": r[1],
            "pp": r[2],
            "accuracy": r[3],
            "info": (r[4] or "").strip(),
            "type": (r[5] or "").replace(" ", "/").strip(),
            "priority": r[6],
            "effects": self.skill_effects(r[7]),
            "crit_rate": r[8],
            "atk_num": r[9],
            "must_hit": bool(r[10]),
            "category_id": r[11],
            "type_id": r[12],
            "skill_type": self.skill_type_name(r[12]),
        }


    # ---------------- 效果标签（借鉴「火の辞典」的 tag 体系） ----------------

    TAG_RULES: tuple[tuple[str, str], ...] = (
        ("先制", r"先制"),
        ("增伤", r"(造成的)?(攻击)?伤害(额外)?(提升|提高|增加)"),
        ("减伤", r"受到的?(攻击)?伤害(额外)?(减少|降低)"),
        ("致命一击", r"致命一击|暴击"),
        ("免伤", r"免疫(受到的)?(攻击)?伤害|抵挡.{0,6}攻击"),
        ("免疫异常", r"免疫.{0,8}(异常|控制|弱化)"),
        ("施加异常", r"令对手(陷入|进入|处于).{0,10}(异常|中毒|烧伤|冻伤|麻痹|害怕|睡眠|冰封|诅咒|感染|焚烬)"),
        ("附加伤害", r"附加.{0,8}(伤害|固定伤害|百分比伤害)"),
        ("固定伤害", r"固定伤害"),
        ("百分比伤害", r"百分比伤害"),
        ("真实伤害", r"真实伤害"),
        ("恢复", r"(恢复|回复|吸取).{0,8}(体力|HP)"),
        ("闪避", r"闪避"),
        ("强化", r"全属性\+|能力(等级)?提升|强化"),
        ("弱化", r"能力(等级)?下降|弱化"),
        ("反伤", r"反弹"),
        ("穿防", r"无视.{0,4}(防御|护盾)"),
        ("回PP", r"恢复.{0,6}PP"),
        ("清PP", r"(减少|消除|清空).{0,6}PP"),
    )


    def build_effect_tags(self, force: bool = False) -> int:
        """扫描技能效果与魂印文本，按关键词打标签，写入 tags 表。

        2026-11-04 修复（四号鱼）：旧实现是「先 delete from tags，再去 seerapi 生成行」，
        一旦 seerapi 不可读（`_q()` 返回空）或中途异常，tags 会被清空却照样写
        tags_built=1 —— 标签功能永久静默失效，且不会自愈。
        现在改成：先把行全部生成完，为空就拒绝动数据；删和插放在同一事务，失败回滚。
        """
        import re as _re

        with self._lock:
            self._kb.executescript(
                """
                CREATE TABLE IF NOT EXISTS tags (
                    kind TEXT NOT NULL,
                    ref_id INTEGER NOT NULL,
                    name TEXT,
                    tag TEXT NOT NULL,
                    PRIMARY KEY (kind, ref_id, tag)
                );
                CREATE INDEX IF NOT EXISTS idx_tags_tag ON tags(tag);
                CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
                """
            )
            done = self._kb.execute("select value from meta where key='tags_built'").fetchone()
            if done and not force:
                return 0

        compiled = [(_re.compile(pat), tag) for tag, pat in self.TAG_RULES]
        rows: list[tuple[str, int, str, str]] = []

        # 技能：skilleffectlink → skill_effect_in_use.info
        for sid, sname, info in self._q(
            """select distinct s.id, s.name, u.info
               from skilleffectlink l
               join skill s on s.id = l.skill_id
               join skill_effect_in_use u on u.id = l.effect_in_use_id"""
        ):
            text = str(info or "")
            for rx, tag in compiled:
                if rx.search(text):
                    rows.append(("skill", int(sid), str(sname or ""), tag))

        # 魂印：soulmark.desc
        for smid, desc in self._q("select id, desc from soulmark"):
            text = str(desc or "")
            for rx, tag in compiled:
                if rx.search(text):
                    rows.append(("soulmark", int(smid), "", tag))

        if not rows:
            logger.warning(
                "[kb] build_effect_tags 生成 0 条标签（seerapi 可能读不到），保留原有 tags 不动"
            )
            return 0

        with self._lock:
            old_count = self._kb.execute("select count(*) from tags").fetchone()[0]
            if old_count and not force and len(rows) < old_count * 0.5:
                logger.warning(
                    "[kb] build_effect_tags 新结果 %d 条不足现有 %d 条的一半，疑上游没读全，已跳过（force=True 可强制重建）",
                    len(rows),
                    old_count,
                )
                return 0
            self._backup_kb("tags-rebuild")
            try:
                self._kb.execute("delete from tags")
                self._kb.executemany(
                    "insert or ignore into tags(kind, ref_id, name, tag) values(?,?,?,?)", rows
                )
                self._kb.execute(
                    "insert into meta(key, value) values('tags_built', '1') "
                    "on conflict(key) do update set value='1'"
                )
                self._kb.commit()
            except Exception:
                self._kb.rollback()
                logger.warning("[kb] build_effect_tags 写入失败，已回滚，原 tags 保留")
                raise
        return len(rows)


    def tag_search(self, tag: str, limit: int = 20) -> tuple[int, list[tuple[str, str, str]]]:
        """按标签反查技能/魂印。返回 (总数, [(kind, name, 说明起点)])。

        2026-11-04（四号鱼）：空串会走 `like '%%'` 命中整张 tags 表（实测 38959 条），
        bot 侧一旦漏传参数就会把全表刷出来。空串直接返回空结果。
        """
        tag = (tag or "").strip()
        if not tag:
            return 0, []
        with self._lock:
            total = self._kb.execute("select count(*) from tags where tag like ?", (f"%{tag}%",)).fetchone()[0]
            rows = self._kb.execute(
                """select kind, name, ref_id from tags where tag like ?
                   order by kind, ref_id limit ?""",
                (f"%{tag}%", limit),
            ).fetchall()
        return total, [(r[0], r[1] or f"#{r[2]}", r[2]) for r in rows]


    def tag_stats(self) -> list[tuple[str, int]]:
        with self._lock:
            return self._kb.execute(
                "select tag, count(*) from tags group by tag order by 2 desc"
            ).fetchall()


