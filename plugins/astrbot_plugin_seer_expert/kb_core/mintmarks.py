# -*- coding: utf-8 -*-
"""Gem and mintmark multi-source lookup and paired-version resolution."""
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


class MintmarkGemMixin:
    _GEM_CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
                   "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


    _GEM_ROMAN = {"Ⅰ": 1, "Ⅱ": 2, "Ⅲ": 3, "Ⅳ": 4, "Ⅴ": 5,
                  "Ⅵ": 6, "Ⅶ": 7, "Ⅷ": 8, "Ⅸ": 9, "Ⅹ": 10}


    def _split_gem_name(self, raw: str) -> tuple[str, int]:
        """把口语化的宝石名拆成（核心词, 等级）。

        「五级焚宝石」→ ("焚", 5)   「焚宝石Lv5」→ ("焚", 5)
        「焚烬宝石Ⅴ」→ («焚烬», 5)  「焚宝石」  → ("焚", 0)
        去掉「宝石」二字再模糊，是因为群友经常把中间的字省掉（焚烬→焚）。
        """
        s = str(raw or "").strip()
        if not s:
            return "", 0
        # 半角罗马 → 全角罗马（群友常打「护罩回溯宝石V」，库里是「Ⅴ」）
        for k, v in (("VIII", "Ⅷ"), ("VII", "Ⅶ"), ("III", "Ⅲ"), ("VI", "Ⅵ"),
                     ("IV", "Ⅳ"), ("IX", "Ⅸ"), ("II", "Ⅱ"), ("X", "Ⅹ"),
                     ("V", "Ⅴ"), ("I", "Ⅰ")):
            s = s.replace(k, v)
        s = s.replace("宝石", "")
        lv = 0
        # ① 带「级」的写法，等级可能在任意位置：「五级焚」「焚Lv5级」
        m = re.search(r"(?:lv|LV|Lv)?\s*([一二三四五六七八九十]|\d{1,2}|[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ])\s*级", s)
        # ② 不带「级」的写法，等级在结尾：「焚Lv5」「焚烬Ⅴ」
        if not m:
            m = re.search(r"(?:lv|LV|Lv)?\s*([一二三四五六七八九十]|\d{1,2}|[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ])$", s)
        if m:
            tok = m.group(1)
            if tok in self._GEM_CN_NUM:
                lv = self._GEM_CN_NUM[tok]
            elif tok in self._GEM_ROMAN:
                lv = self._GEM_ROMAN[tok]
            elif tok.isdigit():
                lv = int(tok)
            if lv:
                # ★ 用「删掉等级片段、保留其余」而不是 s[:m.start()]：
                #   「五级焚」里等级在开头，切前缀会把「焚」也切没。
                s = (s[:m.start()] + s[m.end():]).strip()
        return s, lv


    def lookup_gem(self, name: str) -> dict:
        """按名字查宝石。返回 id / name / level / desc。

        ★ gem 表本身没有效果文本（skill_effect_in_use_id 全为 NULL），
          真正关联在 gemeffectlink(gem_id → skill_effect_in_use_id)。
          只查 gem 表会误判成「库里没有宝石效果」。
        """
        raw = str(name or "").strip()
        if not raw:
            return {}
        rows = self._q(
            "select id, name, level from gem where name = ? or name like ? "
            "order by level desc, id limit 1", (raw, "%" + raw + "%")
        )
        if not rows:
            # ★ 2026-11-16 鱼片报「五级焚宝石」查不到，真名是「焚烬宝石Ⅴ」。
            #   群友的写法普遍是：漏字（焚≠焚烬）、阿拉伯数字（Lv5 / 5级）、
            #   中文数字（五级）、罗马数字（Ⅴ）。所以再走一遍归一化匹配。
            _core, _want = self._split_gem_name(raw)
            if _core:
                cands = self._q(
                    "select id, name, level from gem where name like ? "
                    "order by level desc, id", ("%" + _core + "%",)
                )
                if _want:
                    cands = [r for r in cands if int(r[2] or 0) == _want] or cands
                if cands:
                    rows = [cands[0]]
        if not rows:
            return {}
        gid, gname, level = rows[0]
        desc = ""
        eff = self._q(
            "select u.info from gemeffectlink l "
            "join skill_effect_in_use u on u.id = l.skill_effect_in_use_id "
            "where l.gem_id = ? limit 1", (gid,)
        )
        if eff:
            desc = str(eff[0][0] or "")
        return {"id": gid, "name": gname, "level": level, "desc": desc}


    def _resolve_equip(self, suit: str, title: str, eye: str) -> tuple[str, str, str]:
        """套装 / 称号 / 目镜的默认值 —— **算配置的入口全走这里，别各写一遍**。

        2026-11-16 鱼片定的规则：
          默认            晨曦之星战甲 / 神话 / 漫游者-AH
          提到「裁决」    影翼裁决 / 星光铸就者 / 漫游者-AH（没说称号时才替换）
          显式传「无」    → 这件不要（算裸面板）

        为什么必须是同一个函数：config_view 和 stat_view 各写一遍时，
        stat 那边漏了三件套，导致「无极圣武 stat 2643 vs 配置图 3013」（差 370）。
        """
        _BLANK = {"无", "裸", "裸装", "不带", "none", "None", "null", "-"}
        _s = str(suit or "").strip()
        _t = str(title or "").strip()
        _e = str(eye or "").strip()
        if _s in _BLANK:
            _s = ""
        elif not _s:
            _s = "晨曦之星战甲"
        if _t in _BLANK:
            _t = ""
        elif not _t:
            _t = "星光铸就者" if "裁决" in _s else "神话"
        if _e in _BLANK:
            _e = ""
        elif not _e:
            _e = "漫游者-AH"
        return _s, _t, _e


    def lookup_mintmark(self, name: str) -> dict:
        """按名字查刻印数值（满级六项，**含隐藏加成**）。查不到返回 {}。

        ★ 隐藏数值（2026-11-03 补）：342 条刻印（8.9%）带 ExtraAttriValue，
          平时 desc 里不显示。例：
            雷之霆威  desc 写 攻50 防25 特防25 速30 体90
                     实际   攻53 防28 特防28 速35 体93
          只解析 desc 会把这批（精灵王系列、泰坦系列那批强力印）全算低。

        ★ 关联链（★ max_attr 的 id 是 attr_value_id，不是 mintmark.id，
          所以直接 `where id=?` 查 mintmark_max_attr 永远空）：
            mintmark.id
              → universal_mintmark_part.mintmark_id
              → max_attr_value_id   → mintmark_max_attr.id
              → extra_attr_value_id → mintmark_extra_attr.id

        ★ 取值优先级：
          ① manual_db/mintmark.db 的 MaxAttriValue（数组直读，已含隐藏值）
          ② seerapi 关联链 max_attr + extra_attr
          ③ seerapi desc 解析（不含隐藏值，兜底）
        """
        raw = str(name or "").strip()
        if not raw:
            return {}
        s = raw
        if "·" not in s and "-" not in s:
            # ⓪ 简称 / 系列名 → 全名（aliases.sqlite 的刻印三表，2026-11-06 接上）
            #    例：毛毛 → 45026、梅花 → 42320、青龙 → 40817；
            #    系列名（十年/V10/九霄系列）会展开成成员 id，取第一个。
            try:
                _ids = self.mint_alias_targets(s)
            except Exception:  # noqa: BLE001
                _ids = []
            if _ids:
                row = self._manual_q("mintmark", "select Des from MintMark where ID=?", (int(_ids[0]),))
                if row and row[0][0]:
                    s = str(row[0][0])
            # ① 简称补全：直接精确名优先，其次模糊
            hit = self._q("select id, name from mintmark where name = ? limit 1", (s,))
            if not hit:
                hit = self._q(
                    "select id, name from mintmark where name like ? "
                    "order by length(name), id limit 1", ("%" + s + "%",)
                )
            if hit:
                s = hit[0][1]
        head = self._q("select id, name from mintmark where name = ? order by id limit 1", (s,))
        if not head:
            return {}
        mid, full = head[0]

        # ① manual_db/mintmark.db：MaxAttriValue 已经是含隐藏加成的数组
        #
        # 2026-11-04（四号鱼）：这里原来没有 close —— 所有 return 路径都直接返回，
        # 每查一次刻印就漏一个 manual_db/mintmark.db 的只读连接。
        # Windows 下文件句柄会一直涨，最后 manual_db 自己也更新不了（被自己占住）。
        _mn = self._open_manual("mintmark")
        if _mn is not None:
            try:
                rows = _mn.execute(
                    "select MaxAttriValue, ExtraAttriValue, Hide "
                    "from MintMark where Des = ? order by dbid limit 1", (full,)
                ).fetchall()
                if rows:
                    import json as _json
                    arr = _json.loads(rows[0][0] or "[]")
                    if isinstance(arr, list) and len(arr) >= 6:
                        vals = dict(zip(("atk", "def", "sp_atk", "sp_def", "spd", "hp"),
                                        [int(x or 0) for x in arr[:6]]))
                        extra = _json.loads(rows[0][1] or "[]")
                        return {"id": mid, "name": full, "vals": vals,
                                "extra": extra if isinstance(extra, list) else [],
                                "source": "manual"}
            except Exception as exc:
                logger.debug("[kb] lookup_mintmark 手册源读取失败（%s），回落到 seerapi", exc)
            finally:
                _mn.close()

        # ② seerapi 完整关联链
        try:
            part = self._q(
                "select max_attr_value_id, extra_attr_value_id from universal_mintmark_part "
                "where mintmark_id = ? order by id limit 1", (mid,)
            )
            if part:
                max_id, extra_id = part[0][0], part[0][1]
                vals, extra = {}, []
                if max_id:
                    row = self._q(
                        "select atk, def, sp_atk, sp_def, spd, hp from mintmark_max_attr "
                        "where id = ?", (max_id,)
                    )
                    if row:
                        vals = dict(zip(("atk", "def", "sp_atk", "sp_def", "spd", "hp"),
                                        [int(x or 0) for x in row[0]]))
                if extra_id:
                    row = self._q(
                        "select atk, def, sp_atk, sp_def, spd, hp from mintmark_extra_attr "
                        "where id = ?", (extra_id,)
                    )
                    if row:
                        extra = [int(x or 0) for x in row[0]]
                        for kk, vv in zip(("atk", "def", "sp_atk", "sp_def", "spd", "hp"), extra):
                            if vals:
                                vals[kk] = vals.get(kk, 0) + vv
                if vals:
                    return {"id": mid, "name": full, "vals": vals,
                            "extra": extra, "source": "seerapi"}
        except Exception:
            pass

        # ③ desc 解析兜底（不含隐藏加成）
        info = self._q("select desc from mintmark where id = ?", (mid,))
        if not info:
            return {}
        import re as _re5
        KEYMAP = {"攻击": "atk", "防御": "def", "特攻": "sp_atk",
                  "特防": "sp_def", "速度": "spd", "体力": "hp"}
        vals = {}
        for part in str(info[0][0] or "").split(","):
            if "/" not in part:
                continue
            k, _, v = part.partition("/")
            k = _re5.sub(r"\d+$", "", k.strip())
            v = v.strip()
            key = KEYMAP.get(k)
            if key and v.isdigit():
                vals[key] = int(v)
        if not vals:
            return {}
        return {"id": mid, "name": full, "vals": vals, "extra": [], "source": "desc"}


    def gem_search(self, keyword: str, limit: int = 10) -> list[dict[str, str]]:
        """查宝石效果。

        关键：gem 表本身的 skill_effect_in_use_id 全是 NULL，
        真正的关联在 gemeffectlink（gem_id → skill_effect_in_use_id），
        不走这张表就会以为「库里没有宝石效果」。
        """
        kw = str(keyword or "").strip()
        if not kw:
            return []
        rows = self._q(
            """select g.name, g.level, gc.name, u.info, u.args
               from gem g
               left join gemeffectlink l on l.gem_id = g.id
               left join skill_effect_in_use u on u.id = l.skill_effect_in_use_id
               left join gem_category gc on gc.id = g.category_id
               where g.name like ? or u.info like ?
               order by g.category_id, g.level
               limit ?""",
            (f"%{kw}%", f"%{kw}%", limit),
        )
        return [
            {
                "gem": r[0],
                "level": r[1],
                "category": r[2] or "",
                "effect": (r[3] or "").strip(),
                "args": r[4] or "",
            }
            for r in rows
        ]


    @staticmethod
    def _manual_icon_rows(conn, where: str, args: tuple, limit: int = 8) -> list[dict]:
        """从手册 effectIcon 里取魂印条目。"""
        try:
            cur = conn.cursor()
            rows = cur.execute(
                "SELECT id, tips, come, pet_id, specific_id, intensify, is_adv, kind "
                f"FROM effectIcon WHERE {where} AND tips IS NOT NULL AND tips != '' "
                "ORDER BY id LIMIT ?",
                args + (int(limit),),
            ).fetchall()
        except Exception:
            return []
        out = []
        for r in rows:
            out.append(
                {
                    "id": r[0],
                    "desc": r[1] or "",
                    "come": r[2] or "",
                    "pet_id": r[3] or "",
                    "specific_id": r[4] or "",
                    "intensify": r[5],
                    "is_adv": r[6],
                    "kind": r[7],
                }
            )
        return out


    def soulmark_manual_by_pet(self, pid: int, limit: int = 6) -> list[dict]:
        """按精灵 id 取手册魂印（pet_id 是形如 '[2479]' 的数组文本）。"""
        conn = self._open_manual("effectIcon")
        if conn is None:
            return []
        try:
            rows = self._manual_icon_rows(
                conn, "(pet_id LIKE ? OR specific_id LIKE ?)", (f"%{pid}%", f"%{pid}%"), limit
            )
        finally:
            try:
                conn.close()
            except Exception:
                pass
        return rows


    def soulmark_manual_search(self, keyword: str, limit: int = 6) -> list[dict]:
        """按关键字/来源取手册魂印。"""
        kw = str(keyword or "").strip()
        if not kw:
            return []
        conn = self._open_manual("effectIcon")
        if conn is None:
            return []
        try:
            rows = self._manual_icon_rows(
                conn, "(tips LIKE ? OR come LIKE ?)", (f"%{kw}%", f"%{kw}%"), limit
            )
        finally:
            try:
                conn.close()
            except Exception:
                pass
        return rows


    # ---------------- 刻印（mintmark）检索 ----------------
    _MINT_NOISE = ("之", "的", "专属", "全能", "刻印", "α", "β", "alpha", "beta", "·", " ")


    @staticmethod
    def _mint_norm(name: str) -> str:
        """刻印名归一：α/β 与「a/阿尔法/进阶/升级」等写法统一后再去掉虚词。

        目标：用户打不出 α 时，用 a、阿尔法、进阶版、升级版 都能匹配到同一条。
        """
        t = str(name or "").strip()
        # 1) 先统一修饰词写法
        for src, dst in (
            ("阿尔法", "alpha"), ("ａ", "alpha"),
            ("贝塔", "beta"),
            ("进阶版", "alpha"), ("进阶", "alpha"),
            ("升级版", "alpha"), ("升级", "alpha"),
        ):
            t = t.replace(src, dst)
        # 2) 中文后面挂单个 a/A 也当 alpha
        t = re.sub(r"(?<=[\u4e00-\u9fff])[aA]$", "alpha", t)
        # 3) 去掉虚词与版本修饰（alpha/beta 也当修饰，不参与匹配）
        for w in MintmarkGemMixin._MINT_NOISE:
            t = t.replace(w, "")
        t = t.replace("alpha", "").replace("beta", "")
        return t.lower()


    @staticmethod
    def _mint_total(desc: str) -> int:
        """取每个属性的满级值（斜杠后数字）求和，作为刻印总数值。"""
        total = 0
        for part in str(desc or "").replace("，", ",").split(","):
            part = part.strip()
            if "/" in part:
                m = re.search(r"\d+", part.rsplit("/", 1)[-1])
                if m:
                    total += int(m.group())
            else:
                m = re.search(r"\+?(\d+)", part)
                if m:
                    total += int(m.group(1))
        return total


    # ---------------- 刻印：手册 MintMark（含隐藏/额外数值） ----------------
    _MINT_ATTRS = ("攻击", "防御", "特攻", "特防", "速度", "体力")


    @classmethod
    def _parse_attr_arr(cls, text) -> list[int]:
        """把 '[4, 2, 4, 2, 0, 10]' 解析成 6 个整数（攻/防/特攻/特防/速/体）。"""
        try:
            import json as _j
            arr = _j.loads(text) if isinstance(text, str) else list(text or [])
            vals = [int(x) for x in arr]
        except Exception:
            return [0] * 6
        while len(vals) < 6:
            vals.append(0)
        return vals[:6]


    @classmethod
    def _fmt_attrs(cls, vals: list[int], min_value: int = 1) -> str:
        parts = [f"{n}{v}" for n, v in zip(cls._MINT_ATTRS, vals) if v >= min_value]
        return "，".join(parts) if parts else "（无）"


    def mintmark_manual_search(self, keyword: str, limit: int = 5,
                               style: str = "") -> list[dict]:
        """查手册 MintMark：给出 基础/满级/额外(隐藏) 三段 + 含隐藏的合计。

        ★ 2026-11-08 修：原来只有 `Des LIKE %kw%` + `_mint_norm` 归一化。
          查「九天体」「圣战体」这种**系列+方向**的简称必然 0 条
          （没有任何刻印叫「九天体」），于是静默掉到 SeerAPI 兜底、
          只拿到 desc（不含隐藏值），群里就会看到
          「8/82 是初始值和满级值……隐藏值还得换个写法再问一次」。

          现在先做一次简称解析（九天体 → 九霄之钟；无限 → 圣战之无限α），
          再去查手册。解析失败才走原来的字面匹配。
        """
        kw = str(keyword or "").strip()
        if not kw:
            return []

        # ★ 2026-11-17 bot 报：关键词尾巴带「刻印」二字就查不到。
        #   实测「卡布达攻刻印」0 条 / 「卡布达攻」5 条、「九天体刻印」0 条 / 「九天体」1 条。
        #   因为「系列别名+方向词」那条分支把「攻刻印」当方向词去比了。
        #   群友说话带后缀太正常，入口统剥一次；剥完为空才保留原词
        #   （真有人只搜「刻印」两个字时还得能查）。
        _stripped = re.sub(r"刻印$", "", kw).strip()
        if _stripped:
            kw = _stripped

        names = self._mint_resolve_names(kw, style)

        conn = self._open_manual("mintmark")
        if conn is None:
            return []
        try:
            rows = self._mint_query_chain(conn, kw, names, limit, style)
        finally:
            try:
                conn.close()
            except Exception:
                pass

        return self._mint_build_output(rows, limit)


    def _mint_resolve_names(self, kw: str, style: str = "") -> list[str]:
        """把关键词解析成候选全名列表（简称/系列/方向 → 实际存的名字）。

        2026-11-16 从 mintmark_manual_search 里抽出来的 —— 原来那方法 386 行，
        文件里最大。逻辑一行没改，只是搬到独立方法，好单独读、单独测。
        """
        names = [kw]
        try:
            # style="" → 单查刻印没有精灵上下文，统一先给物攻版（行为可预期），
            #            另一版由 mint_paired_version 在输出里列出来。
            # style="special" 等 → 调用方知道精灵是谁，按它的流派分流。
            #   ★ 2026-11-08：bot 实测「空元行者和伏尔格安都出圣战之渊α（物攻版），
            #     特攻精灵直接白给」—— 因为这里原先硬编码 physical。
            fill = self.complete_mint_series([kw], "", "", style or "physical")
            got = [x for x in (fill.get("mints") or []) if x and x != kw]
            names = got + names
        except Exception:  # noqa: BLE001
            pass
        try:
            hint = self.lookup_mintmark(kw) or {}
            full = str(hint.get("name") or "").strip()
            if full and full != kw and full not in names:
                names.insert(0, full)
        except Exception:  # noqa: BLE001
            pass

        return names


    def _mint_query_chain(self, conn, kw: str, names: list[str],
                          limit: int, style: str = "") -> list:
        """兜底查询链：按优先级依次尝试，谁先命中用谁。

        顺序（每步都是 `if not rows:` 才进下一个）：
          ⓪-a 角数筛选（五角/四角/三角/二角）
          ⓪    系列别名（奥特曼联动 → 光与暗系列）
          ⓪-b  系列名直接命中（和平星）
          ⓪-c  系列别名 + 方向词（卡布达攻）
          ①    名字匹配 · ② 模糊 · …

        ★ 顺序不能乱 —— 每个分支的注释里都写了反例（比如「和平星」
          如果排在名字匹配后面，会被上游模糊匹配截成 1 条）。
        ★ conn 由调用方开、调用方关，这里不碰 close。
        """
        rows = []          # ★ 原来在主方法的 try 外面，拆出来要带进来
        cur = conn.cursor()
        # ⓪-a 几角筛选（2026-11-09 加，P7）
        #
        #   玩家说「五角/四角/三角/二角」= 这颗刻印给了六项里的几项。
        #   之前 bot 完全没有这个概念，问「五角刻印」直接返回 0 条，
        #   而 CLI 的 mint_picker 早就有（corner 字段 + --corner 参数）。
        #   这里补上：关键词命中角数词就全表筛一遍。
        #
        #   ⚠ 返回条数由 limit 控制，五角刻印上千条，调用方要自己截。
        _CW = {"六角": 6, "五角": 5, "四角": 4, "三角": 3,
               "二角": 2, "两角": 2, "一角": 1}
        _cw = None
        for _w, _n in _CW.items():
            if _w in kw:
                _cw = _n
                break
        if _cw is not None and not rows:
            try:
                _allr = cur.execute(
                    "SELECT Des, BaseAttriValue, MaxAttriValue, ExtraAttriValue, Hide, Grade, Rarity, AttriValue, Type, EffectDes "
                    "FROM MintMark"
                ).fetchall()
                def _nz(r):
                    # ★ 2026-11-09：MaxAttriValue 为空的老式小刻印
                    #   （微型攻击刻印 / 小型防御刻印…，共 1049 条）
                    #   会算成「0 角」，其实它们是**一角**（只给一项）。
                    #   MaxAttriValue 空时退回 AttriValue。
                    v = self._parse_attr_arr(r[2])
                    if not any(v):
                        v = self._parse_attr_arr(r[7])
                    return v
                #   ★ 2026-11-09（鱼片指出）：**只对全能刻印算几角**。
                #     Type=0 是老版「能力刻印」（微型攻击刻印那种，不用升级就有数值）
                #     Type=1/4 是「技能刻印」（撞击刻印那种，给某个技能加效果）
                #     两类都不是全能刻印，谈几角会污染结果。
                rows = [r for r in _allr
                        if r[8] == 3 and sum(1 for x in _nz(r) if x) == _cw]
                rows.sort(key=lambda r: -sum(_nz(r)))
            except Exception:  # noqa: BLE001
                pass
        # ⓪ 系列别名（2026-11-08）
        #
        #   玩家按「联动作品」叫系列，官方按「图案/主题」命名，名字对不上：
        #     奥特曼联动 → 官方「光与暗系列」（class 85）
        #     铁甲小宝联动 → 卡布达专属刻印（不属于任何系列）
        #
        #   ★ 别名一律读 aliases overlay 的 mintmark_class_aliases 表，
        #     **不要在代码里硬编码**（我第一版写了 MINT_CLASS_ALIAS 常量，
        #     那样加新联动就得改代码，而且实例里跑的和工作区两份会漂）。
        #   加别名：往 overlay 的 mintmark_class_aliases 插 (外号, class_id)。
        #
        #   ★ 只在**精确等于某个系列别名**时生效 —— 带方向词的（奥特曼攻）
        #     走 ④ 那条分支，那里会先拆方向再映射。
        if not rows:
            try:
                _alias_cid = None
                for (_cid,) in self._alias_q(
                    "select target_id from mintmark_class_aliases where name=?", (kw,)
                ):
                    _alias_cid = int(_cid)
                    break
                if _alias_cid:
                    rows = cur.execute(
                        "SELECT Des, BaseAttriValue, MaxAttriValue, ExtraAttriValue, Hide, Grade, Rarity, AttriValue, Type, EffectDes "
                        "FROM MintMark WHERE MintmarkClass = ? ORDER BY ID LIMIT ?",
                        (_alias_cid, int(limit) * 4),
                    ).fetchall()
            except Exception:  # noqa: BLE001
                pass
        # ⓪-b 系列名直接命中（2026-11-08）
        #
        #   ★ 必须排在 ① 名字匹配之前。反例：「和平星」——
        #     名字 LIKE '%和平星%' 本来能命中 13 条（和平星-双鱼座/白羊座/…），
        #     但上游 lookup_mintmark 的模糊匹配会先把「和平星」解析成
        #     「和平星-双鱼座」塞进 names 第一位，于是只精确命中 1 条。
        #     系列名是**集合**语义，比单条名优先。
        if not rows:
            try:
                _cid0 = cur.execute(
                    "select ID from MintMarkClass where ClassName like ? limit 1",
                    (f"%{kw}%",),
                ).fetchone()
                if _cid0:
                    rows = cur.execute(
                        "SELECT Des, BaseAttriValue, MaxAttriValue, ExtraAttriValue, Hide, Grade, Rarity, AttriValue, Type, EffectDes "
                        "FROM MintMark WHERE MintmarkClass = ? ORDER BY ID LIMIT ?",
                        (_cid0[0], int(limit) * 4),
                    ).fetchall()
            except Exception:  # noqa: BLE001
                pass
        # ⓪-c 「系列别名 + 方向词」（2026-11-08）
        #
        #   实例：「卡布达攻」—— 卡布达是铁甲小宝联动主角，玩家用它代指
        #   **整个和平星系列**（13 条），方向词再筛攻最高的。
        #
        #   ★ 必须排在 ① 名字匹配之前：否则 lookup_mintmark("卡布达攻")
        #     会先命中「卡布达超级形态专属全能刻印」塞进 names，
        #     ① 就只返回那一条专属印了。
        if not rows:
            _DIRS = (("特攻", 2), ("物攻", 0), ("主攻", -1),
                     ("攻", -1), ("体", 5), ("速", 4), ("防", 1), ("特防", 3))
            for _w, _ix in _DIRS:
                if not (kw.endswith(_w) and len(kw) > len(_w)):
                    continue
                _h = kw[: -len(_w)]
                # ★ 只查**别名表**（玩家外号：卡布达/铁甲小宝/奥特曼），
                #   **不查 ClassName**。
                #   原因：官方系列名（九天/圣战/和平星）有自己的处理路径 ——
                #     「九天攻」→ 单条 九曲之刃（配装只能选一个）
                #     「和平星攻」→ ④ 的名字片段匹配本来就能全中 13 条
                #   这里要是把 ClassName 也算进来，「九天攻」会被升级成
                #   整个九天系列 8 条，等于把配装场景搞坏了。
                _cid5 = None
                try:
                    for (_c6,) in self._alias_q(
                        "select target_id from mintmark_class_aliases where name=?", (_h,)
                    ):
                        _cid5 = int(_c6)
                        break
                except Exception:  # noqa: BLE001
                    pass
                if _cid5:
                    _cand5 = cur.execute(
                        "SELECT Des, BaseAttriValue, MaxAttriValue, ExtraAttriValue, Hide, Grade, Rarity, AttriValue, Type, EffectDes "
                        "FROM MintMark WHERE MintmarkClass = ? LIMIT 60",
                        (_cid5,),
                    ).fetchall()
                    # ★ 2026-11-08：有 style 时**先按流派筛一遍再排序**。
                    #   不筛的后果（实测）：光与暗系列「奥特曼攻」
                    #   物攻向也拿到「大地神迹」(攻0/特攻72)，
                    #   因为按 max(atk,sp_atk) 排序时它和「辉光永恒」(攻72) 并列、
                    #   取了排前面的那个。特攻版把物攻版的位置抢了。
                    if _cand5 and style:
                        _want_atk = style != "special"

                        def _keep(_r):
                            _m = self._parse_attr_arr(_r[2])
                            _a = _m[0] if len(_m) > 0 else 0
                            _sa = _m[2] if len(_m) > 2 else 0
                            return (_a > 0 and _sa == 0) if _want_atk else (_sa > 0 and _a == 0)
                        _filtered = [r for r in _cand5 if _keep(r)]
                        if _filtered:
                            _cand5 = _filtered
                    if _cand5:
                        def _dv(_r):
                            _m = self._parse_attr_arr(_r[2])
                            if _ix == -1:
                                return max(_m[0] if len(_m) > 0 else 0,
                                           _m[2] if len(_m) > 2 else 0)
                            return _m[_ix] if len(_m) > _ix else 0
                        rows = sorted(_cand5, key=_dv, reverse=True)
                break
        # ① 按候选名逐个 LIKE（先全名后原名）
        if not rows:
            for nm in names:
                rows = cur.execute(
                    "SELECT Des, BaseAttriValue, MaxAttriValue, ExtraAttriValue, Hide, Grade, Rarity, AttriValue, Type, EffectDes "
                    "FROM MintMark WHERE Des LIKE ? LIMIT ?",
                    (f"%{nm}%", int(limit) * 4),
                ).fetchall()
                if rows:
                    break
        # ② 归一化兜底（去「之/的/专属/全能」等虚词后全表比对）
        if not rows:
            for nm in names:
                nkw = self._mint_norm(nm)
                if not nkw:
                    continue
                for r in cur.execute(
                    "SELECT Des, BaseAttriValue, MaxAttriValue, ExtraAttriValue, Hide, Grade, Rarity FROM MintMark"
                ):
                    nn = self._mint_norm(r[0])
                    if nn == nkw or nkw in nn:
                        rows.append(r)
                        if len(rows) >= int(limit) * 4:
                            break
                if rows:
                    break
        # ③ 系列名兜底（2026-11-08 加）
        #
        #    刻印名通常**不含系列名**，所以按名字 LIKE 永远查不到：
        #      光与暗系列（class 85）的 6 条成员叫
        #      大地神迹 / 辉光永恒 / 深渊瞥视 / 恶念缚魂 / 超限审判 / 时空秩守
        #      → 按「光与暗」搜名字必然 0 条，bot 只能回「查不到」。
        #    但手册 MintMarkClass 表里明明有这个系列，MintMark.MintmarkClass 也
        #    指向它。所以最后一环直接按系列名反查成员。
        #
        #    另注：奥特曼那 3 条（迪迦/赛罗/贝利亚专属）的 MintmarkClass = 0，
        #    它们**不属于任何系列**，只能按「奥特曼」搜名字命中，别指望系列查法。
        if not rows:
            try:
                # 外号映射已在 ⓪ 处理过（精确匹配），这里就是原词
                _cls_kw = kw
                cid = cur.execute(
                    "select ID from MintMarkClass where ClassName like ? limit 1",
                    (f"%{_cls_kw}%",),
                ).fetchone()
                if cid:
                    rows = cur.execute(
                        "SELECT Des, BaseAttriValue, MaxAttriValue, ExtraAttriValue, Hide, Grade, Rarity, AttriValue, Type, EffectDes "
                        "FROM MintMark WHERE MintmarkClass = ? ORDER BY ID LIMIT ?",
                        (cid[0], int(limit) * 4),
                    ).fetchall()
            except Exception:  # noqa: BLE001
                pass
        # ④ 「名字片段 + 方向词」兜底（2026-11-08 加）
        #
        #    实例：「奥特曼攻」—— 3 个奥特曼刻印（迪迦/赛罗/贝利亚专属）
        #    的 MintmarkClass 全是 0（不属于任何系列），③ 系列兜底也无效；
        #    但按名字 LIKE '%奥特曼%' 能命中 3 条，再用「攻」按主攻项挑最高的。
        #
        #    方向词按长度优先匹配（「特攻」必须先于「攻」），避免把「特攻」
        #    吃成「攻」。索引对应 MaxAttriValue 六项：atk,def,sp_atk,sp_def,spd,hp
        if not rows:
            _DIR_TAIL = (
                ("特攻", 2), ("物攻", 0), ("主攻", -1),
                ("攻", -1), ("体", 5), ("速", 4), ("防", 1), ("特防", 3),
            )
            for _word, _idx in _DIR_TAIL:
                if not (kw.endswith(_word) and len(kw) > len(_word)):
                    continue
                _head = kw[: -len(_word)]
                # ★ head 先查「系列别名」（overlay 的 mintmark_class_aliases）：
                #   玩家说「奥特曼攻」，官方系列叫「光与暗系列」、成员名里也不含
                #   「奥特曼」，直接按名字搜只会命中迪迦/赛罗/贝利亚那 3 条专属印
                #   （玩家根本不考虑它们）。
                _alias_cid2 = None
                try:
                    for (_cid4,) in self._alias_q(
                        "select target_id from mintmark_class_aliases where name=?",
                        (_head,),
                    ):
                        _alias_cid2 = int(_cid4)
                        break
                except Exception:  # noqa: BLE001
                    pass
                _cand = []
                if _alias_cid2:
                    _cand = cur.execute(
                        "SELECT Des, BaseAttriValue, MaxAttriValue, ExtraAttriValue, Hide, Grade, Rarity, AttriValue, Type, EffectDes "
                        "FROM MintMark WHERE MintmarkClass = ? LIMIT 60",
                        (_alias_cid2,),
                    ).fetchall()
                # ① 系列名（奥特曼→光与暗 / 君子→四君子）
                if not _cand:
                    try:
                        _cid3 = cur.execute(
                            "select ID from MintMarkClass where ClassName like ? limit 1",
                            (f"%{_head}%",),
                        ).fetchone()
                        if _cid3:
                            _cand = cur.execute(
                                "SELECT Des, BaseAttriValue, MaxAttriValue, ExtraAttriValue, Hide, Grade, Rarity, AttriValue, Type, EffectDes "
                                "FROM MintMark WHERE MintmarkClass = ? LIMIT 60",
                                (_cid3[0],),
                            ).fetchall()
                    except Exception:  # noqa: BLE001
                        _cand = []
                # ② 系列没命中，再按名字片段
                if not _cand:
                    _cand = cur.execute(
                        "SELECT Des, BaseAttriValue, MaxAttriValue, ExtraAttriValue, Hide, Grade, Rarity, AttriValue, Type, EffectDes "
                        "FROM MintMark WHERE Des LIKE ? LIMIT 60",
                        (f"%{_head}%",),
                    ).fetchall()
                if _cand:
                    def _dir_val(_r):
                        _mx = self._parse_attr_arr(_r[2])
                        if _idx == -1:      # 「攻」= 主攻项（物攻/特攻取大）
                            return max(_mx[0] if len(_mx) > 0 else 0,
                                       _mx[2] if len(_mx) > 2 else 0)
                        return _mx[_idx] if len(_mx) > _idx else 0
                    _cand = sorted(_cand, key=_dir_val, reverse=True)
                    rows = _cand
                break
        return rows


    def _mint_build_output(self, rows: list, limit: int) -> list[dict]:
        """rows → 去重 + 构造 dict + 按六项和排序。

        按名字去重：灵籁·伴夏 有 42235 和 45026 两条数值完全一样，
        查「毛毛」会列两遍，只留先出现的。
        """
        out = []
        # ★ 2026-11-08 去重：同名字可能有多条 id ——
        #   实例：灵籁·伴夏 有 42235 和 45026 两条、数值完全一样，
        #   查「毛毛」会重复列出两遍。按名字去重，只保留先出现的那条。
        _seen_names: set[str] = set()

        # ★ 2026-11-16：这里原先直接写 r[7] / r[8] / r[9]，但主查询的 SELECT
        #   只有 7 列（Des, Base, Max, Extra, Hide, Grade, Rarity）——
        #   只有「多查了几列」的分支才凑得齐，走窄 SELECT 就 IndexError。
        #   实测触发：查「灵籁伴夏」（精确命中单条，走窄的）。
        def _f(i: int, default=""):
            """安全取字段 —— 有些查询分支的 SELECT 列数不够（见下面注释）。"""
            return r[i] if len(r) > i else default

        for r in rows:
            if len(out) >= int(limit):
                break
            if _f(0) in _seen_names:
                continue
            _seen_names.add(_f(0))
            base = self._parse_attr_arr(_f(1))
            mx = self._parse_attr_arr(_f(2))
            extra = self._parse_attr_arr(_f(3))
            # ★ 2026-11-09：MaxAttriValue 为空的老式刻印（初级全能/烈焰纹章/
            #   微型体力刻印这些，共上千条）要退回 AttriValue 取数值，
            #   否则「六角」查出来合计是 0，看着自相矛盾。
            #   这类刻印没有成长空间，AttriValue 就是它的最终值。
            if not any(mx):
                mx = self._parse_attr_arr(_f(7))
            # MaxAttriValue 已含隐藏值：可见满级 = 满级 - 隐藏
            total_all = sum(mx)
            total_visible = total_all - sum(extra)
            out.append(
                {
                    "name": _f(0),
                    "base": base,
                    "max": mx,
                    "extra": extra,
                    "hide": _f(4),
                    "grade": _f(5),
                    "total": total_visible,
                    "total_with_extra": total_all,
                    # ★ 2026-11-09（P7）：几角 = 六项里有几项有值。
                    #   玩家说「五角/四角/三角/二角」就是按这个分的：
                    #     六角 = 六项全有（全库仅 2 条：谱尼专属全能刻印B、
                    #            星辰万象·天启星魂专属全能刻印）
                    #     五角 = 绝大多数 PVP 刻印（2426 条）
                    #     二角 = 只给两项（无极圣武那种「二角极差」）
                    #   ★ 2026-11-09（鱼片指出）：**只有全能刻印才谈几角**。
                    #     Type=3 → 全能刻印（有 MaxAttriValue，谈到几角）
                    #     Type=0 → 老版「能力刻印」（不用升级就有数值，不是全能）
                    #     Type=1/4 → 「技能刻印」（给某个技能加效果，没有属性值）
                    #   后两类 corner 一律给 None，免得被误当成「一角 / 零角」。
                    "corner": (sum(1 for x in mx if x) if _f(8) == 3 else None),
                    "is_universal": _f(8) == 3,
                    # ★ 2026-11-09（P7）：刻印大类。玩家口中的「几角」只对全能刻印成立，
                    #   但有几个**名字里带「全能」却不是全能**的老刻印
                    #   （高级全能刻印 / 全国巅峰联赛专属全能刻印 / 王者级均衡刻印…），
                    #   它们是 Type=0 的老版「能力刻印」—— 不用升级就有数值。
                    #   输出时要明说，免得群友按名字误会。
                    "kind": self._MINT_KIND.get(_f(8), ""),
                    # ★ 2026-11-09：技能刻印（Type=1）的属性值全是 0，
                    #   真正的信息在 EffectDes（「先制+1」「威力+15」「固定伤害+50」）。
                    #   不返回这个字段，查技能刻印等于查了个空壳。
                    "effect": str(_f(9) or "").strip(),
                }
            )
        # ★ 2026-11-17 bot 报：「初级青龙体力刻印」这种六项全 0 的空壳排在最前，
        #   看着像正经数据其实啥都没有。它们是升级前的低阶印 —— 不能删
        #   （有人可能就找这个），但排到最后，并标 _empty 让调用方能识别。
        for it in out:
            it["_empty"] = (it.get("total_with_extra") or 0) == 0 and not it.get("max_vals")
        out.sort(key=lambda x: (x.get("_empty", False),
                                -(x["total_with_extra"] or 0),
                                len(x["name"])))
        return out


    def mint_paired_version(self, name: str) -> str:
        """找同系列的「成对版」：攻/特攻互换，其余四项完全相同。

        九天 / 圣战 / V8 这些系列里，物攻版和特攻版是成对设计的：
            九曲之刃 攻63  ↔  九曲之光 特攻63
            九霄之钟 体116 ↔  九霄之灵 体116
            圣战之渊α ↔ 圣战之鸿α
            圣战之锋α[Ⅰ] ↔ 圣战之舞α[Ⅰ]
            V8-05（体·物攻）↔ V8-06（体·特攻）

        ★ 为什么需要：`seer_mintmark` 是**单查刻印**，没有精灵上下文，
          只能给一版（默认物攻）。不提示另一版的话，特攻精灵的玩家照抄
          就会少一大截面板 —— 「九天体」抄成九霄之钟，特攻精灵该拿九霄之灵。

        返回成对版的名字；没有配对（如赤洲龙子、黄金残影那种单一定向）返回 ""。
        """
        nm = str(name or "").strip()
        if not nm:
            return ""
        target = self.lookup_mintmark(nm) or {}
        v1 = target.get("vals") or {}
        if not v1:
            return ""
        a1, s1 = int(v1.get("atk") or 0), int(v1.get("sp_atk") or 0)
        if a1 and s1:            # 双攻印（如圣战之无限、帝皇·无极），没有单边配对
            return ""
        if not a1 and not s1:    # 纯防/纯速/纯体印，方向不靠攻区分
            return ""
        rest1 = tuple(int(v1.get(k) or 0) for k in ("def", "sp_def", "spd", "hp"))
        main1 = max(a1, s1)
        try:
            siblings = self.mint_series_members(nm) or []
        except Exception:  # noqa: BLE001
            return ""

        # ★ 不能要求「其余四项完全相同」——同系列里存在**不对称成对**：
        #   拿瓦·熔岩 防32 特攻47 特防32 速34 体135
        #   拿瓦·焚阳 防33 攻46  特防33 速33 体135   ← 每项差 1
        #   所以改成「方向相反 + 数值够接近」，取差异最小的那个。
        TOL = 5          # 四项 + 主攻项的总容差；完全对称的 diff=0，拿瓦是 4
        best = None      # (diff, name)
        for other in siblings:
            if other == nm:
                continue
            o = self.lookup_mintmark(other) or {}
            v2 = o.get("vals") or {}
            if not v2:
                continue
            a2, s2 = int(v2.get("atk") or 0), int(v2.get("sp_atk") or 0)
            # 方向必须相反：我物攻它特攻，或我特攻它物攻
            if not ((a1 > 0 and s1 == 0 and a2 == 0 and s2 > 0)
                    or (s1 > 0 and a1 == 0 and a2 > 0 and s2 == 0)):
                continue
            rest2 = tuple(int(v2.get(k) or 0) for k in ("def", "sp_def", "spd", "hp"))
            diff = sum(abs(rest1[i] - rest2[i]) for i in range(4))
            diff += abs(main1 - max(a2, s2))       # 主攻项本身也可能差（47 vs 46）
            if best is None or diff < best[0]:
                best = (diff, other)
        if best is not None and best[0] <= TOL:
            return best[1]
        return ""


    def mintmark_search(self, keyword: str, limit: int = 6) -> list[dict]:
        """按刻印名检索：忽略「之/的/专属/全能/刻印」等虚词，支持包含匹配与候选返回。"""
        kw = str(keyword or "").strip()
        if not kw:
            return []
        conn = None
        rows = []
        try:
            conn = self._open_seer_raw()
            if conn is None:
                return []
            cur = conn.cursor()
            rows = cur.execute(
                "SELECT id, name, desc, rarity_id FROM mintmark WHERE name LIKE ? LIMIT ?",
                (f"%{kw}%", int(limit) * 3),
            ).fetchall()
            if not rows:
                allrows = cur.execute(
                    "SELECT id, name, desc, rarity_id FROM mintmark"
                ).fetchall()
                nkw = self._mint_norm(kw)
                scored = []
                for r in allrows:
                    nn = self._mint_norm(r[1])
                    if not nn or not nkw:
                        continue
                    if nn == nkw:
                        scored.append((0, r))
                    elif nkw in nn:
                        scored.append((1, r))
                    elif len(nkw) >= 2 and nn.startswith(nkw[:2]):
                        scored.append((2, r))
                scored.sort(key=lambda x: x[0])
                rows = [r for _, r in scored[: int(limit) * 3]]
        except Exception:
            rows = []
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        out = [
            {
                "id": r[0],
                "name": r[1],
                "desc": r[2],
                "rarity_id": r[3],
                "total": self._mint_total(r[2]),
            }
            for r in rows[: int(limit)]
        ]
        # 总和高的优先；同分按名字短的优先（通常是基础版）
        out.sort(key=lambda x: (-x["total"], len(x["name"])))
        return out


    # ---------------- 宝石等级表（附加件，走 seerapi） ----------------

    def gem_view(self, keyword: str = "") -> dict:
        """宝石逐级数值（36 类 / 245 条）。

        ★ 为什么不写进 facts：宝石是**结构化可枚举数据**。
          写死进文本必然过时（而且一次能列 245 行，facts 装不下）。
          这类东西就该做成工具查；facts 只放「怎么理解、怎么用」。

        数据链：gem(245) → gemeffectlink → skill_effect_in_use(52896)
               类别在 gem_category(36)
        ⚠️ 工作区 `_manual_all/gems.db` 是旧副本，CLI 的 `ls gem` 也不读它 ——
           真实数据在 seerapi，别去翻那个文件。

        keyword：
          ""            → 只返回类别目录（36 类 + 每类几级），不吐 245 条明细
          "威力" / "真实伤害" / "强能" → 返回该类逐级数值
        """
        kw = str(keyword or "").strip()
        try:
            cats = {r[0]: r[1] for r in self._q("select id, name from gem_category")}
            rows = self._q(
                """select g.id, g.name, g.level, g.category_id,
                          (select u.info from gemeffectlink l
                             join skill_effect_in_use u on u.id = l.skill_effect_in_use_id
                            where l.gem_id = g.id limit 1)
                   from gem g order by g.category_id, g.level"""
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("[kb] gem_view 查询失败：%s", exc)
            return {"error": f"{type(exc).__name__}: {exc}", "categories": [], "matched": 0}

        if not rows:
            return {"error": "gem 表读不到数据（seerapi 可能缺表）", "categories": [], "matched": 0}

        bycat: dict[str, list[dict]] = {}
        for _gid, gname, level, cat, info in rows:
            cname = cats.get(cat, f"类别{cat}")
            bycat.setdefault(cname, []).append({
                "name": re.sub(r"\[/?[^\]]*\]", "", str(gname or "")).strip(),
                "level": int(level or 0),
                "info": re.sub(r"\[/?[^\]]*\]", "", str(info or "")).replace("|", " / ").strip(),
            })

        if not kw:
            return {
                "mode": "catalog",
                "total_categories": len(bycat),
                "total_items": len(rows),
                "catalog": [{"category": c, "levels": len(v),
                             "range": f"{v[0]['name']} → {v[-1]['name']}"}
                            for c, v in bycat.items()],
                "matched": 0,
                "hint": "传关键词查具体数值，如「威力」「真实伤害」「强能」。"
                        "库里的正式名可能比俗称长（真伤宝石 → 真实伤害宝石）。",
            }

        hit = {c: v for c, v in bycat.items()
               if kw in c or any(kw in it["name"] for it in v)}
        if not hit:
            near = [c for c in bycat if any(ch in c for ch in kw)]
            return {
                "mode": "search", "keyword": kw, "categories": [], "matched": 0,
                "hint": f"没有匹配「{kw}」的宝石。"
                        + (f"相近类别：{'、'.join(near[:5])}。" if near else "")
                        + "俗称和正式名对不上时换个写法（真伤宝石 → 真实伤害宝石）。",
            }
        items = list(hit.items())[:3]
        return {
            "mode": "search", "keyword": kw,
            "matched": len(hit),
            "truncated": len(hit) > 3,
            "categories": [{"category": c, "levels": v} for c, v in items],
        }


