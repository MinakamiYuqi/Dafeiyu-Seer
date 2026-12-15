# -*- coding: utf-8 -*-
"""Official glossary, alias resolution, and pet search."""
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

logger = logging.getLogger(__name__)

_STAT_KEYS = ("atk", "def", "sp_atk", "sp_def", "spd", "hp")
DELETE_FACTS_MAX_HITS = 20
DELETE_FACTS_MIN_KEYWORD = 2


class GlossaryAliasMixin:
    # ---------------- 名词/语法词条检索（手册 buff/effectDes/skill_effect/te_xing） ----------------

    # ★ 名字照**游戏客户端新 U 端的三个切换档**（2026-11-25 鱼片给图核对）：
    #   档① 精灵专属名词 / 档② 通用效果名词、时点名词 / 档③ 语法解释
    #   kind=6 原来这里写「规则名词」、下面 _ANNOTATE_KINDS 写「通用效果」——
    #   两套名字各写一遍必然漂（坑 25）。以客户端为准：**通用效果名词**。
    _EFFECTDES_KINDS = {
        0: "免疫类",
        1: "精灵专属名词",
        2: "异常状态",
        3: "伤害类型",
        4: "语法解释",
        5: "时点名词",
        6: "通用效果名词",
    }


    # ────────────────────────────────────────────────────────────
    # 语义层：glossary_view —— 官方词条的唯一判定源
    #
    # 两边的能力原来各缺一半：
    #   · CLI 能「按类别列词条」「无参数列类别」，bot 没有
    #   · bot 有「宝石」特判（走 gem_search），CLI 没有
    #   · bot 会附「参数占位说明」，CLI 没有
    # 现在统一到这里，呈现层只决定排版。
    # ────────────────────────────────────────────────────────────
    GLOSSARY_CATEGORIES = [
        ("语法", "未触发/执行/转化/全属性/之后/然后/以 这类判定用语"),
        ("时点", "回合开始时/被击败/击败/登场时/使用技能时 这类时点"),
        ("专属", "精灵专属名词（四象门/六芒阵/失体…）"),
        ("异常", "异常状态定义（中毒/流血/麻痹…）"),
        ("通用", "通用效果名词（秒杀/放逐/驱逐/闪避/最优系别…）"),
        ("通用效果", "同上（旧称「规则名词」，2026-11-25 按客户端 UI 改名，旧名仍可查）"),
        ("伤害", "伤害类型（固定/百分比/真实/致死…）"),
        ("免疫", "免疫类词条"),
    ]


    def glossary_view(self, keyword: str = "", kind: str = "", limit: int = 6,
                      pet: str = "") -> dict[str, Any]:
        """官方词条的语义层。

        判定字段：
          categories  —— 无参数时该列出哪些类别（附说明）
          empty_hint  —— 任何空结果的提示原文
          args_hint   —— 参数占位 {0}/{1} 的说明（有词条时才给）

        ★ 2026-11-08 新增 pet 参数：按精灵查专属名词。
          原来只能 `seer.py pet <名>` 看【专属效果】段，
          但「查词条」这一类操作应该都能在 glossary 下完成，不用记两个命令。
          底层就是 pet_effects()（effectDes.monster 逗号串匹配）。
        """
        kw = str(keyword or "").strip()
        kd = str(kind or "").strip()
        pt = str(pet or "").strip()

        view: dict = {
            "mode": "none",
            "keyword": kw,
            "kind": kd,
            "pet": None,
            "rows": [],
            "categories": [],
            "empty_hint": None,
            "args_hint": None,
        }

        # ⓪ 按精灵查专属名词（最高优先，有 pet 参数就不用看 kind/keyword）
        if pt:
            view["mode"] = "pet"
            try:
                pets = self.find_pets(pt)
            except Exception:
                pets = []
            if not pets:
                view["empty_hint"] = f"未收录精灵「{pt}」，换个写法或先用 alias 查。"
                return view
            pid, pname = pets[0]
            view["pet"] = {"id": pid, "name": pname}
            try:
                effs = self.pet_effects(pid) or []
            except Exception:
                effs = []
            rows = []
            for r in effs:
                nm = (r.get("name") or "").strip()
                if not nm:
                    continue
                if kw and (kw not in nm and kw not in (r.get("desc") or "")):
                    continue
                rows.append({"name": nm, "desc": (r.get("desc") or "").strip(),
                             "kind": "专属"})
            view["rows"] = rows
            if not rows:
                if kw:
                    view["empty_hint"] = f"「{pname}」的专属名词里没有匹配「{kw}」的。"
                else:
                    view["empty_hint"] = (
                        f"「{pname}」没有专属名词条目 —— 不是每只精灵都有"
                        "（effectDes 里 monster 字段为空的就没有）。")
            return view

        # ① 按类别列
        if kd:
            view["mode"] = "kind"
            try:
                rows = self.glossary_by_kind(kd, limit=limit if limit > 10 else 300)
            except Exception:
                rows = []
            if kw:
                rows = [r for r in rows
                        if kw in (r.get("name") or "") or kw in (r.get("desc") or "")]
            view["rows"] = list(rows or [])
            if not view["rows"]:
                names = "/".join(n for n, _ in self.GLOSSARY_CATEGORIES)
                view["empty_hint"] = f"类别「{kd}」没有词条（可用：{names}）。"
            return view

        # ② 无参数 → 列类别
        if not kw:
            view["mode"] = "categories"
            view["categories"] = list(self.GLOSSARY_CATEGORIES)
            return view

        # ③ 宝石特判：效果在 gemeffectlink，不在 gem 表本体
        if "宝石" in kw:
            try:
                gems = self.gem_search(kw, 8)
            except Exception:
                gems = []
            if gems:
                view["mode"] = "gem"
                view["rows"] = list(gems)
                return view

        # ④ 普通词条搜索
        view["mode"] = "search"
        try:
            rows = self.glossary_search(kw, limit)
        except Exception:
            rows = []
        view["rows"] = list(rows or [])
        if not view["rows"]:
            view["empty_hint"] = (
                f"手册词条里没搜到「{kw}」。"
                "可以换个更短的词（如「吸血」而不是「吸血效果」）再试，"
                "或说明是哪只精灵的专属词条（专属效果用 seer_effect）。"
            )
            return view
        view["args_hint"] = (
            "（模板里的 {0}/{1}/{2} 是参数占位，具体数值看该技能/魂印的实际文本；"
            "需要某只精灵的专属效果用 seer_effect）"
        )
        return view


    def glossary_by_kind(self, label: str, limit: int = 30) -> list[dict]:
        """按类别列出词汇（label 可为：精灵专属/异常状态/语法/时点/通用效果/免疫/伤害类型）。

        ★ 2026-11-25：kind=6 按游戏客户端新 U 端的 UI 改名「通用效果名词」；
          「规则 / 规则名词」作为**旧名保留**在 mapping 里，免得旧调用或模型沿用旧词就查不到。
        """
        mapping = {
            "精灵专属": 1, "专属名词": 1, "专属": 1,
            "异常状态": 2, "异常": 2,
            "伤害类型": 3, "伤害": 3,
            "语法": 4, "语法解释": 4,
            "时点": 5, "时点解释": 5, "时点名词": 5,
            "通用效果": 6, "通用": 6, "规则": 6, "规则名词": 6,
            "免疫": 0, "免疫类": 0,
        }
        key = None
        for k, v in mapping.items():
            if k in str(label or ""):
                key = v
                break
        if key is None:
            return []
        conn = self._open_manual("effectDes")
        if conn is None:
            return []
        try:
            rows = conn.execute(
                "select coalesce(kinddes,''), coalesce(desc,'') from effectDes "
                "where kind=? order by id limit ?",
                (key, int(limit)),
            ).fetchall()
        except Exception:
            return []
        finally:
            try:
                conn.close()
            except Exception:
                pass
        return [
            {"src": self._EFFECTDES_KINDS.get(key, "词条"), "name": kd, "desc": str(d)[:300]}
            for kd, d in rows
        ]


    def glossary_search(self, keyword: str, limit: int = 6) -> list[dict]:
        """在手册各词条库里搜「通用效果名 / 异常状态 / 特性 / 语法模板」。

        覆盖：
          buff.desc / tag            通用 buff 词条（吸血、减伤、致命一击…）
          effectDes.kinddes / desc   异常状态词条
          skill_effect.info / tagA   技能效果语法（含参数占位）
          effectInfo.info / analyze  效果解析版
          te_xing.Des / Intro        特性词条
          effectag.tag               效果标签词表
          effectbuff.Name / Desc     套装/印记类
        """
        kw = str(keyword or "").strip()
        if not kw:
            return []
        like = f"%{kw}%"
        out: list[dict] = []

        # ① 手册语法/词条定义：effectDes 里 kinddes 精确命中的条目
        #    kind=4 是「语法解释」（未触发 / 先制 / 当回合 / 致命一击…）
        conn = self._open_manual("effectDes")
        if conn is not None:
            try:
                for kd, desc, kind in conn.execute(
                    "select coalesce(kinddes,''), coalesce(desc,''), coalesce(kind,0) "
                    "from effectDes where kinddes = ? order by id",
                    (kw,),
                ).fetchall():
                    label = self._EFFECTDES_KINDS.get(int(kind or 0), "词条")
                    out.append({"src": label, "name": kd, "desc": str(desc)[:300]})
            except Exception:
                pass
            finally:
                try:
                    conn.close()
                except Exception:
                    pass


        def _q(db: str, sql: str, args: tuple, fmt) -> None:
            conn = self._open_manual(db.replace(".db", ""))
            if conn is None:
                return
            try:
                for row in conn.execute(sql, args).fetchall():
                    item = fmt(row)
                    if item:
                        out.append(item)
            except Exception:
                pass
            finally:
                try:
                    conn.close()
                except Exception:
                    pass

        # buff 词条
        _q("buff", "select coalesce(tag,''), desc from buff where desc like ? or tag like ? limit ?",
           (like, like, limit),
           lambda r: {"src": "buff", "name": r[0] or "(无名)", "desc": str(r[1])[:260]})
        # 异常状态
        _q("effectDes", "select coalesce(kinddes,''), desc, coalesce(kind,0) from effectDes where desc like ? or kinddes like ? limit ?",
           (like, like, limit),
           lambda r: {"src": self._EFFECTDES_KINDS.get(int(r[2] or 0), "异常状态"),
                      "name": r[0] or "(无)", "desc": str(r[1])[:260]})
        # 技能效果语法
        _q("skill_effect", "select coalesce(tagA,''), info from skill_effect where info like ? or tagA like ? limit ?",
           (like, like, limit),
           lambda r: {"src": "技能语法", "name": r[0] or "(无标签)", "desc": str(r[1])[:260]})
        # 效果解析版
        _q("effectInfo", "select coalesce(info,''), coalesce(analyze,'') from effect where info like ? or analyze like ? limit ?",
           (like, like, limit),
           lambda r: {"src": "效果解析", "name": "(模板)", "desc": (str(r[0]) or str(r[1]))[:260]})
        # 特性
        _q("te_xing", "select coalesce(Des,''), coalesce(Desc,'') from te_xing where Des like ? or Desc like ? limit ?",
           (like, like, limit),
           lambda r: {"src": "特性", "name": r[0] or "(无)", "desc": str(r[1])[:260]})
        # 效果标签
        _q("effectag", "select coalesce(tag,''), '' from effectag where tag like ? limit ?",
           (like, limit),
           lambda r: {"src": "效果标签", "name": r[0], "desc": ""})
        # 套装/印记
        _q("effectbuff", "select coalesce(Name,''), coalesce(Desc,'') from effectbuff where Name like ? or Desc like ? limit ?",
           (like, like, limit),
           lambda r: {"src": "套装/印记", "name": r[0] or "(无)", "desc": str(r[1])[:260]})

        if not out:
            out = self.glossary_by_kind(kw, limit)

        # 去重 + 截断
        seen, uniq = set(), []
        for it in out:
            key = (it["src"], it["name"], it["desc"][:40])
            if key in seen:
                continue
            seen.add(key)
            uniq.append(it)
        return uniq[: int(limit)]


    # ---------------- 玩家俗称 → 最新形态（进化链） ----------------
    # ── aliases.sqlite（2026-11-06 起真正接上）──────────────────────────
    # 这个库由 seer_info 每小时同步，里面有：
    #   pet_aliases              368 条精灵俗称
    #   mintmark_aliases           7 条刻印简称（毛毛/梅花/青龙/白虎/朱雀/玄武）
    #   mintmark_class_aliases     9 条系列别名（九霄系列/k14/k15/泳池系列…）
    #   mintmark_series_members   16 条系列成员（十年/V10 各自 8 个 id）
    # **在此之前 expert 从来没打开过它**，所以这些简称一直查不到。
    def _aliases_path(self) -> str:
        return os.path.join(os.path.dirname(os.path.abspath(self.seer_path)), "aliases.sqlite")


    def _alias_q(self, sql: str, args: tuple = ()) -> list[tuple]:
        """查 aliases.sqlite：**先 overlay（本地自用），空则回主库**。

        overlay = aliases_local_overlay.sqlite，seer_info 同步后会把它合并回主库，
        所以往 overlay 里加的简称不会被上游更新冲掉。
        """
        base = os.path.dirname(os.path.abspath(self.seer_path))
        for fname in ("aliases_local_overlay.sqlite", "aliases.sqlite"):
            path = os.path.join(base, fname)
            if not os.path.isfile(path):
                continue
            try:
                con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=3)
            except sqlite3.Error:
                continue
            try:
                rows = con.execute(sql, args).fetchall()
            except sqlite3.Error:
                rows = []
            finally:
                con.close()
            if rows:
                return rows
        return []


    def mint_alias_targets(self, name: str) -> list[int]:
        """刻印简称/系列名 → 候选刻印 id 列表（aliases.sqlite 的三张表）。"""
        key = str(name or "").strip()
        if not key:
            return []
        ids: list[int] = []
        # ① 直接简称
        for (tid,) in self._alias_q(
            "select target_id from mintmark_aliases where name=?", (key,)
        ):
            ids.append(int(tid))
        if ids:
            return ids
        # ② 系列名 → 成员
        for (tid,) in self._alias_q(
            "select target_id from mintmark_series_members where name=?", (key,)
        ):
            ids.append(int(tid))
        if ids:
            return ids
        # ③ 系列别名 → 分类 id，再取该分类下所有刻印
        for (cid,) in self._alias_q(
            "select target_id from mintmark_class_aliases where name=?", (key,)
        ):
            for (mid,) in self._manual_q(
                "mintmark", "select ID from MintMark where MintmarkClass=?", (int(cid),)
            ):
                ids.append(int(mid))
        return ids


    def alias_lookup(self, name: str) -> int | None:
        """「炎魔」「上古炎兽」这类俗称/旧形态名 → 最新形态的 pet_id。

        顺序：先查实时人工表 `kb.pet_alias`，再查预编译统一别名表 `idx_unified_alias`。
        """
        key = str(name or "").strip()
        if not key:
            return None
        try:
            row = self._kb.execute(
                "select pet_id from pet_alias where alias=?", (key,)
            ).fetchone()
            if row:
                return int(row[0])
        except Exception:
            pass
        try:
            row2 = self._kb.execute(
                "select pet_id from idx_unified_alias where alias=? order by priority desc limit 1",
                (key,),
            ).fetchone()
            if row2:
                return int(row2[0])
        except Exception:
            pass
        return None


    def add_alias(self, alias: str, pet_id: int, note: str = "") -> None:
        key = str(alias or "").strip()
        if not key or not pet_id:
            return
        self._kb.execute(
            "insert into pet_alias(alias, pet_id, note, updated_at) values(?,?,?,?) "
            "on conflict(alias) do update set pet_id=excluded.pet_id, "
            "note=excluded.note, updated_at=excluded.updated_at",
            (key, int(pet_id), note, time.time()),
        )
        try:
            self._kb.execute(
                "insert or replace into idx_unified_alias(alias, pet_id, source, priority) "
                "values(?, ?, 'kb_pet_alias', 100)",
                (key, int(pet_id)),
            )
        except Exception:
            pass
        self._kb.commit()


    def alias_of(self, pet_id: int) -> list[str]:
        try:
            rows = self._kb.execute(
                "select alias from pet_alias where pet_id=?", (int(pet_id),)
            ).fetchall()
        except Exception:
            return []
        return [r[0] for r in rows]


    def _apply_typo(self, text: str) -> str:
        """按 TYPO_MAP 纠正玩家常打错的精灵名（长键优先，避免短键抢先替换）。"""
        out = str(text or "")
        for wrong in sorted(self.TYPO_MAP, key=len, reverse=True):
            if wrong in out:
                out = out.replace(wrong, self.TYPO_MAP[wrong])
        return out


    def find_pets(self, name: str, limit: int = 5) -> list[tuple[int, str]]:
        """按名字找精灵：先看俗称映射，再按种族值最高的形态优先。

        查不到时按 TYPO_MAP 纠错再查一次（龙啖/龙淡/龙炎 → 龙琰，柯尔霍得 → 柯尔霍德…），
        纠错只补空结果，不影响正常命中。
        """
        name = (name or "").strip()
        if not name:
            return []
        alias_id = self.alias_lookup(name)
        if alias_id:
            head = self._q("select id, name from pet where id=?", (alias_id,))
            if head:
                # ★ 别名精确命中就是权威，不要再拼「名字里含这几个字」的杂项候选。
                #   2026-11-03 实例：查「神盖」→ 别名指向 #4766 灭战神决·盖亚，
                #   旧逻辑又把 find_pets_plain('神盖') 匹配到的「战神·盖亚(#2780)」
                #   「战神盖亚(#1845)」一并附上，输出成「共 3 个形态」，自己制造歧义。
                #   别名表里一条外号对应一只，就该只返回这一只。
                return [tuple(head[0])]
        found = self.find_pets_plain(name, limit)
        if found:
            return found
        fixed = self._apply_typo(name)
        if fixed and fixed != name:
            return self.find_pets(fixed, limit)
        return found


    def _pet_power(self, pet_id: int) -> int:
        """种族值总和（觉醒后优先），用于「同名多形态取最强」排序。"""
        try:
            both = self.pet_stats_both(pet_id)
        except Exception:
            return 0
        best = 0
        for key in ("awakened", "base"):
            st = both.get(key) or {}
            if not st:
                continue
            total = sum(int(st.get(k) or 0) for k in ("atk", "def", "sp_atk", "sp_def", "spd", "hp"))
            best = max(best, total)
        return best


    def find_pets_plain(self, name: str, limit: int = 5) -> list[tuple[int, str]]:
        """不带俗称跳转的原始查找：同名多形态按种族值排序。

        例：尤纳斯 → 优先「原始黑洞·尤纳斯」；索伦森 → 「混沌魔君索伦森」；
            谱尼 → 「圣灵谱尼」。
        """
        name = (name or "").strip()
        if not name:
            return []

        # 支持直接给编号（例：4875 / #4875）
        digits = name.lstrip("#").strip()
        if digits.isdigit():
            rows = self._q("select id, name from pet where id=?", (int(digits),))
            if rows:
                return rows[:limit]

        like = f"%{name}%"
        stripped = name.replace("·", "").replace("・", "").replace(" ", "")
        cands: list[tuple[int, str]] = []
        seen: set[int] = set()

        for rows in (
            self._q("select id, name from pet where name=?", (name,)),
            self._q("select id, name from pet where name like ? limit 40", (like,)),
            self._q(
                "select id, name from pet where replace(replace(name,'·',''),' ','') like ? limit 40",
                (f"%{stripped}%",),
            ),
        ):
            for pid, pname in rows:
                if pid not in seen:
                    seen.add(pid)
                    cands.append((pid, pname))

        if not cands:
            # seerapi 里没有 → 回退手册（新精灵往往手册先到）
            return self.manual_find_pets(name, limit)

        # 完全同名且只有一个候选时直接返回，省掉算种族值
        if len(cands) == 1:
            return cands[:limit]

        scored = []
        for pid, pname in cands:
            power = self._pet_power(pid)
            # 名字里带「·」的多数是进阶/异名形态，同种族值时略优先
            bonus = 1 if ("·" in pname) else 0
            scored.append((power, bonus, pid, pname))
        scored.sort(key=lambda x: (-x[0], -x[1], len(x[3])))

        # 完全同名（老版本）在种族值并列时放前面
        out = [(pid, pname) for _, _, pid, pname in scored[:limit]]
        return out


    def pet_types(self, pet_id: int) -> list[str]:
        """精灵属性：type_id 指向 element_type_combination（双属性）或 element_type（单属性）。"""
        rows = self._q(
            """select a.name, b.name from pet p
               join element_type_combination c on c.id = p.type_id
               left join element_type a on a.id = c.primary_id
               left join element_type b on b.id = c.secondary_id
               where p.id = ?""",
            (pet_id,),
        )
        if rows:
            a, b = rows[0]
            return [x for x in (a, b) if x]
        rows = self._q(
            "select e.name from pet p join element_type e on e.id=p.type_id where p.id=?",
            (pet_id,),
        )
        if rows:
            return [rows[0][0]]
        # seerapi 没这只 → 用手册的 Type 当 type_id 查属性组合（两套表 id 同源）
        mrow = self._manual_pet_row(pet_id)
        if mrow and mrow[2]:
            rows = self._q(
                """select a.name, b.name from element_type_combination c
                   left join element_type a on a.id = c.primary_id
                   left join element_type b on b.id = c.secondary_id
                   where c.id = ?""",
                (mrow[2],),
            )
            if rows:
                a, b = rows[0]
                return [x for x in (a, b) if x]
        return []


    def pet_type(self, pet_id: int) -> str:
        types = self.pet_types(pet_id)
        return "/".join(types)


