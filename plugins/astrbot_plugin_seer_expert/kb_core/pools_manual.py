# -*- coding: utf-8 -*-
"""Peak arena pools, rank ban, and manual 6-DB attached bundle queries."""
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


class PoolsManualMixin:
    _STATUS_CAT_RE = __import__("re").compile(r"^([\u4e00-\u9fa5]{2,6}类)异常状态")


    def pool_data_version(self) -> str:
        """pvp.db 的数据版本。

        2026-11-14 加：模型曾经在没有任何日期依据时自己编了个「10-30 那期」，
        而实际 pvp.db 的 ban_* 档期字段是空的。这里给出真实可追溯的版本号：
        优先取 manual_sync 落盘的 `.version` 旁注，没有就退到文件 mtime。
        游戏内「巅峰圣战精灵池」页面顶部显示的就是这个时间戳
        （实测 2026-11-13 19:00:33 对应上游文件名 pvp_20261113190033.db）。
        """
        import datetime as _dt
        try:
            path = os.path.join(self.manual_db_dir(), "pvp.db")
        except Exception:
            return ""
        if not os.path.isfile(path):
            return ""
        # ① 优先：manual_sync 落的上游文件名（pvp_20261113190033.db → 2026-11-13 19:00:33）
        try:
            vpath = path + ".version"
            if os.path.isfile(vpath):
                raw = open(vpath, encoding="utf-8").read().strip()
                m = re.search(r"_(\d{8})(\d{6})", raw)
                if m:
                    d, tm = m.group(1), m.group(2)
                    return f"{d[:4]}-{d[4:6]}-{d[6:8]} {tm[:2]}:{tm[2:4]}"
        except Exception:
            pass
        # ② 兜底：本地同步时间
        try:
            return _dt.datetime.fromtimestamp(os.path.getmtime(path)).strftime("%Y-%m-%d %H:%M")
        except Exception:
            return ""


    def _pool_rows(self) -> list[tuple[str, list[str], str]]:
        """读手册同步下来的 pvp.db，返回 [(池名, 精灵名列表, 截止时间)]。"""
        import json as _json

        rows = self._manual_q("pvp", "select name, pet, time from pvp")
        if not rows:
            return []
        names = {}
        for pid, pname in self._q("select id, name from pet"):
            names[int(pid)] = str(pname)
        if not names:
            for pid, pname in self._manual_q("pets", "select ID, Name from pets"):
                names[int(pid)] = str(pname)
        out = []
        for key, pets, deadline in rows:
            try:
                ids = _json.loads(str(pets).replace("'", '"'))
            except Exception:
                ids = []
            out.append((str(key), [names.get(int(i), f"#{i}") for i in ids], str(deadline or "")))
        return out


    @staticmethod
    def _pool_label(key: str) -> str:
        # 与手册「巅峰圣战精灵池」标签保持一致
        if key == "ban_0":
            return "禁止池（限0）"
        if key == "ban_2":
            return "限制池（限2）"
        if key == "ban_3":
            return "准限制池（限3）"
        if key.startswith("cost_"):
            return f"大师竞技点 {key.split('_')[1]} 点"
        if key.startswith("expert_"):
            return "专家禁用池"
        return key


    def rank_ban_list(self) -> list[dict]:
        """竞技限制池的**往期投票**记录（按投票期次）。

        ★ 2026-12-12 改口径：这张表**不再是「当前生效名单」的来源**。
          当前竞技限制池请读 `pool_list()` 里的 ban_0 / ban_2 / ban_3（手册 pvp.db）。
          本表存的是每期投票结果的历史快照，上游是 flash 的 Pvp_vote.xml，
          可能长期停在旧期次（2026-12 实测停在 20261127 期）。
          表本身也可能不存在（没同步过），所以这里一律不抛：读不到就返回 []，
          调用方按「没有往期记录」处理，不许因此让命令挂掉。
        """
        import json as _json
        import time as _time

        try:
            rows = self._kb.execute(
                "select period, kind, quota, start_ts, end_ts, pets, ranklimit1, ranklimit2 "
                "from rank_ban order by start_ts desc"
            ).fetchall()
        except sqlite3.Error:
            return []
        if not rows:
            return []

        names = {}
        for pid, pname in self._q("select id, name from pet"):
            names[int(pid)] = str(pname)
        now = _time.time()
        out = []
        for period, kind, quota, t1, t2, pets, rl1, rl2 in rows:
            try:
                ids = _json.loads(pets or "[]")
            except Exception:
                ids = []
            out.append({
                "period": str(period),
                "kind": str(kind),
                "quota": int(quota or 0),
                "start": float(t1 or 0),
                "end": float(t2 or 0),
                "active": bool(t1 and t2 and float(t1) <= now <= float(t2)),
                "pets": [names.get(int(i), f"#{i}") for i in ids],
                "ranklimit": int(rl1 or 0),
            })
        return out


    POOL_ALIASES = {
        "限0": "ban_0", "限零": "ban_0", "禁用0": "ban_0",
        "限2": "ban_2", "限二": "ban_2", "禁用2": "ban_2",
        "限3": "ban_3", "限三": "ban_3", "禁用3": "ban_3",
        "专家": "expert_0",
        "0费": "cost_0", "6费": "cost_6", "10费": "cost_10",
        "20费": "cost_20", "35费": "cost_35",
    }


    def pool_match(self, arg: str) -> dict | None:
        """把「限二 / 限三 / 35 / 专家」这类说法解析成**单个**池子。"""
        kw = (arg or "").strip()
        if not kw:
            return None
        # ★ 成组说法不是「某一个池」，这里要明确说「不归我管」（返回 None），
        #   交给 pool_group。不拦的话「大师」会靠下面的模糊包含**随便**命中 cost_0
        #   （第一个 label 里带「大师」的档），看着像成功了、其实只给了一档。
        try:
            if self.pool_group(kw):
                return None
        except Exception:      # noqa: BLE001
            pass
        pools = self.pool_list()
        key = self.POOL_ALIASES.get(kw)
        if key:
            for p in pools:
                if p["key"] == key:
                    return p
        for p in pools:
            if kw in p["label"] or kw in p["key"]:
                return p
        return None


    #: 成组说法：一个词指多个池。**组名的唯一真源** —— 别的地方不要再写
    #: `if arg in ("竞技", "限制", "竞技池")` 这种副本（口径会分裂）。
    #:
    #: 「竞技」在游戏里就是 ban_0/ban_2/ban_3 那一套：限0 禁止、限2 限制、限3 准限制。
    #: 「大师」是另一套按编队点数分的池（cost_*）。
    #:
    #: ★ 只收**整词、无歧义**的说法：「限制」这类词 ban_2 的 label「限制池（限2）」里就有，
    #:   映射成组会让原本查限2 的人拿到三个池 —— 那种词留给 POOL_ALIASES / pool_match。
    POOL_GROUPS = {
        "竞技": ("ban_0", "ban_2", "ban_3"),
        "竞技池": ("ban_0", "ban_2", "ban_3"),
        "竞技限制池": ("ban_0", "ban_2", "ban_3"),
        "巅峰竞技": ("ban_0", "ban_2", "ban_3"),
        "大师": ("cost_0", "cost_6", "cost_10", "cost_20", "cost_35"),
        "大师竞技点": ("cost_0", "cost_6", "cost_10", "cost_20", "cost_35"),
        "费用池": ("cost_0", "cost_6", "cost_10", "cost_20", "cost_35"),
    }


    def pool_group(self, arg: str) -> list[dict]:
        """把「竞技 / 大师」这类**成组说法**解析成多个池（按 POOL_GROUPS 里的顺序）。

        不是组名 → 返回 `[]`（那不是错误，交给 `pool_match` / `pool_search` 继续）。

        ★ 为什么非要有这一层（2026-12-12）：`pool_match("竞技")` 原来是纯模糊包含，
          而 label 里带「竞技」二字的只有 `cost_35` 的「**大师竞技点** 35 点」——
          于是「竞技」被解析成了大师池的一档，跟出图那边（`normalize_mode` → arena）
          给出两套名单。组的判定必须**先于**模糊匹配。
        ★ 为什么不把三档合成一个大名单：限0/限2/限3 是**不同的处罚档**，
          玩家问的就是「这被限几」，糊在一起反而丢信息。
        """
        kw = (arg or "").strip().replace(" ", "").replace("　", "")
        keys = self.POOL_GROUPS.get(kw)
        if not keys:
            return []
        try:
            pools = self.pool_list()
        except Exception:      # noqa: BLE001
            return []
        by_key = {p["key"]: p for p in pools}
        return [by_key[k] for k in keys if k in by_key]


    def pool_list(self) -> list[dict]:
        return [
            {"key": k, "label": self._pool_label(k), "pets": pets, "deadline": d}
            for k, pets, d in self._pool_rows()
        ]


    # ────────────────────────────────────────────────────────────
    # 语义层：pool_view —— 巅峰池的唯一判定源
    #
    # 两边原来的能力互补：
    #   · CLI 只能「按精灵查它在哪些池」
    #   · bot 还能「列所有池」「查某池里有哪些精灵」
    # 现在统一到 pool_view，CLI 补上后两种。
    # ────────────────────────────────────────────────────────────
    def pool_view(self, pool: str = "", pet: str = "") -> dict[str, Any]:
        """巅峰池的语义层。

        mode:
          "pet"   给了 pet       → 这只精灵在哪些池
          "match" 给了 pool      → 这个池里有哪些精灵
          "list"  都没给         → 列出所有池
        判定字段：empty_hint
        """
        pt = str(pet or "").strip()
        pl = str(pool or "").strip()
        view: dict = {
            "mode": "list", "pet": pt, "pool": pl,
            "hits": [], "pools": [], "matched": None, "group": [],
            "empty_hint": None,
            # 2026-11-14：真实数据版本，避免模型自行编造档期
            "version": self.pool_data_version(),
        }

        if pt:
            view["mode"] = "pet"
            try:
                hits = self.pool_search(pt) or []
            except Exception:
                hits = []
            view["hits"] = list(hits)
            if not hits:
                view["empty_hint"] = f"「{pt}」当前不在任何池子里。"
            return view

        try:
            pools = self.pool_list() or []
        except Exception:
            pools = []
        view["pools"] = list(pools)
        if not pools:
            view["empty_hint"] = "还没有池子数据。"
            return view

        if not pl:
            view["mode"] = "list"
            return view

        view["mode"] = "match"
        # ★ 成组说法先行（「竞技」= ban_0/ban_2/ban_3）。必须排在 pool_match 前面：
        #   模糊匹配会把「竞技」命到「大师竞技点 35 点」上（2026-12-12 修）。
        try:
            grp = self.pool_group(pl)
        except Exception:      # noqa: BLE001
            grp = []
        if grp:
            view["mode"] = "match_group"
            view["group"] = grp
            return view
        try:
            m = self.pool_match(pl)
        except Exception:
            m = None
        view["matched"] = m
        if not m:
            # ★ 把组名也列出来（2026-12-12）：只说 label 的话，模型不知道「竞技」「大师」
            #   这两种成组说法是合法的 —— 它就会自己去猜近义词，猜歪了又落到模糊匹配上。
            view["empty_hint"] = (
                f"没有叫「{pl}」的池子。可选："
                + "、".join(x["label"] for x in pools[:12])
                + "。也可以说「竞技」（限0/限2/限3 三档）或「大师」（竞技点 5 档）。"
            )
        return view


    def pool_search(self, pet_name: str) -> list[dict]:
        kw = (pet_name or "").strip()
        if not kw:
            return []
        return [p for p in self.pool_list() if any(kw in name for name in p["pets"])]


    def status_structured(self, category: str = "", limit: int = 80) -> list[dict[str, str]]:
        """结构化异常状态：分类走关联表、抗性走 resistance_category，比正则准。"""
        rows = self._q(
            """select b.id, b.name, b.desc, coalesce(r.name,'无') as resist
               from battle_effect b
               left join resistance_category r on r.id = b.resistance_id
               order by b.id"""
        )
        links: dict[int, list[str]] = {}
        for eid, tname in self._q(
            """select l.battle_effect_id, t.name from battleeffectcategorylink l
               join battle_effect_type t on t.id = l.type_id"""
        ):
            links.setdefault(int(eid), []).append(str(tname))

        out: list[dict[str, str]] = []
        for eid, name, desc, resist in rows:
            cats = links.get(int(eid), [])
            cat_text = "/".join(cats) if cats else "未分类"
            if category and not any(category in c for c in cats):
                continue
            out.append({
                "id": str(eid), "name": str(name), "category": cat_text,
                "resist": str(resist), "desc": (desc or "").strip(),
                "icon": str(eid),          # abnormal/{id}.png
            })
            if len(out) >= limit:
                break
        return out


    def manual_db_dir(self) -> str:
        return os.path.join(os.path.dirname(os.path.abspath(self._kb_path)), "manual_db")


    def _manual_q(self, name: str, sql: str, args: tuple = ()) -> list[tuple]:
        """查询手册同步下来的数据库（manual_db/{name}.db）。"""
        path = os.path.join(self.manual_db_dir(), f"{name}.db")
        if not os.path.isfile(path):
            return []
        try:
            con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=3)
        except sqlite3.Error:
            return []
        try:
            return con.execute(sql, args).fetchall()
        except sqlite3.Error:
            return []
        finally:
            con.close()


    # ── 手册 pets.db 回退（2026-11-06 加）──────────────────────────────
    # 手册源（火の辞典）比 seerapi 快。实例：圣光灵神SP(#13311) 属于
    # 「同序号双形态」——手册 pets.db 已有完整种族值/技能表/介绍，
    # 而 seerapi 的 pet 表还没这一行（只有魂印和名词挂在 13311 下）。
    # 这里一律**只做加法**：seerapi 查得到就原样返回，查空才回退手册，
    # 保证现有精灵的查询路径一个字都不变。

    def _manual_pet_row(self, pet_id: int) -> tuple:
        """手册 pets.db 取一只（只要书页条目 isBook=1）。

        字段顺序（改 SQL 时必须和 _manual_pet_stats 里的解包顺序保持一致）：
            0 ID / 1 Name / 2 Type / 3 Atk / 4 SpAtk / 5 Def / 6 SpDef / 7 Spd / 8 HP
            9 des / 10 LearnableMoves / 11 ExtraMoves / 12 PetClass
            13 NewAtk / 14 NewDef / 15 NewSpAtk / 16 NewSpDef / 17 NewSpd / 18 NewHP
            （New* 是觉醒后种族值，全库只有 28 只非空，和 seerapi.pet_advance 的 28 条对应）
        """
        rows = self._manual_q(
            "pets",
            """select ID, Name, Type, Atk, SpAtk, Def, SpDef, Spd, HP,
                      des, LearnableMoves, ExtraMoves, PetClass,
                      NewAtk, NewDef, NewSpAtk, NewSpDef, NewSpd, NewHP
               from pets where ID=? and isBook=1 limit 1""",
            (int(pet_id),),
        )
        return tuple(rows[0]) if rows else ()


    def manual_find_pets(self, name: str, limit: int = 5) -> list[tuple[int, str]]:
        """手册里按名字找精灵，按种族和降序（与 seerapi 侧「同名取最强」一致）。"""
        name = (name or "").strip()
        if not name:
            return []
        rows = self._manual_q(
            "pets",
            """select ID, Name from pets
               where isBook=1 and Name like ?
               order by (coalesce(Atk,0)+coalesce(SpAtk,0)+coalesce(Def,0)
                        +coalesce(SpDef,0)+coalesce(Spd,0)+coalesce(HP,0)) desc
               limit ?""",
            (f"%{name}%", int(limit)),
        )
        return [(int(r[0]), r[1]) for r in rows]


    @staticmethod
    def _manual_move_ids(*blobs) -> list[tuple[int, int]]:
        """把手册的 LearnableMoves / ExtraMoves 摊平成 [(技能ID, 学习等级)]。

        手册存的是 Python dict 字面量（单引号），用 literal_eval 而不是 json.loads。
        """
        out: list[tuple[int, int]] = []
        seen: set[int] = set()
        for blob in blobs:
            if not blob:
                continue
            data = blob
            if isinstance(blob, str):
                try:
                    data = ast.literal_eval(blob)
                except (ValueError, SyntaxError):
                    continue
            if not isinstance(data, dict):
                continue
            for key in ("Move", "AdvMove", "SpMove"):
                for item in data.get(key) or []:
                    if not isinstance(item, dict):
                        continue
                    try:
                        sid = int(item.get("ID"))
                    except (TypeError, ValueError):
                        continue
                    if sid in seen:
                        continue
                    seen.add(sid)
                    try:
                        lv = int(item.get("LearningLv") or 0)
                    except (TypeError, ValueError):
                        lv = 0
                    out.append((sid, lv))
        return out


    # ── 手册跨库关联（2026-11-06）──────────────────────────────────────
    # manual_db 是 15 个彼此独立的 sqlite 文件，原先只能一个一个查，
    # 没法像 seerapi 那样 JOIN。但关联字段其实都在：
    #     effectDes.monster    → 精灵 id（多为单值，少量逗号分隔，如 '4321,4400'）
    #     mintmark.MonsterID   → 专属精灵 id
    #     petEffectIcon.id     → 精灵 id（⚠️ 只覆盖 id≥2724 的 1078 只）
    #     pets.LearnableMoves  → 技能 id 列表（Python dict 字面量，需应用层解析）
    #     pvp.pet              → 池内精灵 id 列表
    # 这里用 ATTACH 把它们拼成一个连接，就能写跨库 JOIN 了。

    _MANUAL_BUNDLE_DEFAULT = ("pets", "moves", "effectDes", "mintmark", "effectIcon", "petEffectIcon", "te_xing")


    def manual_bundle(self, *names: str):
        """把若干手册库 ATTACH 到同一个内存连接，返回可用跨库 JOIN 的连接。

        用完必须 close()——它持有 6 个文件句柄。
        """
        con = sqlite3.connect(":memory:", timeout=3)
        for n in names or self._MANUAL_BUNDLE_DEFAULT:
            p = os.path.join(self.manual_db_dir(), f"{n}.db")
            if not os.path.isfile(p):
                continue
            try:
                con.execute(f'ATTACH DATABASE ? AS "{n}"', (p,))
            except sqlite3.Error:
                continue
        return con


    def manual_pet_bundle(self, pet_id: int) -> dict[str, Any]:
        """手册里一只精灵的全部关联：名词 / 专属刻印 / 技能 id / 魂印文本。"""
        out: dict[str, Any] = {"pet": None, "terms": [], "mintmarks": [], "skills": [], "soulmarks": [], "soulmark": ""}
        con = self.manual_bundle()
        try:
            row = con.execute(
                "select ID, Name, Type, PetClass from pets.pets where ID=? and isBook=1", (pet_id,)
            ).fetchone()
            if row:
                out["pet"] = {"id": row[0], "name": row[1], "type": row[2], "pet_class": row[3]}
            # 名词：monster 可能是 '3311' 或 '4321,4400'
            for r in con.execute(
                """select id, kinddes, desc, kind from effectDes.effectDes
                   where ',' || replace(monster, ' ', '') || ',' like ?""",
                (f"%,{pet_id},%",),
            ):
                out["terms"].append({"id": r[0], "name": r[1], "desc": (r[2] or "").strip(), "kind": r[3]})
            # 专属刻印
            for r in con.execute(
                """select ID, Des, MaxAttriValue from mintmark.MintMark
                   where ',' || replace(replace(MonsterID, '[', ''), ']', '') || ',' like ?""",
                (f"%,{pet_id},%",),
            ):
                out["mintmarks"].append({"id": r[0], "name": r[1], "max_attr": r[2]})
            # 魂印：effectIcon.tips 才是全文主库（2162 条，全覆盖），
            # petEffectIcon 只是「带图标的子集」（1200 条，容易误判成缺数据）。
            # ⚠️ pet_id 是数组格式 '[3311]' / '[3311,3329]'，只能用 LIKE。
            try:
                rows = con.execute(
                    """select id, tips from effectIcon.effectIcon
                       where ',' || replace(replace(pet_id, '[', ''), ']', '') || ',' like ?
                       order by id""",
                    (f"%,{pet_id},%",),
                ).fetchall()
            except sqlite3.Error:
                rows = []
            if rows:
                out["soulmarks"] = [
                    {"id": r[0], "text": (r[1] or "").strip()} for r in rows
                ]
                out["soulmark"] = "|".join(x["text"] for x in out["soulmarks"])
            # 技能：JSON 在 pets 里，用 Python 解析后去 moves 查
            r = con.execute(
                "select LearnableMoves, ExtraMoves, SpExtraMoves from pets.pets where ID=?", (pet_id,)
            ).fetchone()
            if r:
                pairs = self._manual_move_ids(r[0], r[1], r[2])
                ids = [sid for sid, _ in pairs]
                if ids:
                    ph = ",".join("?" * len(ids))
                    rows = con.execute(
                        f"select id, name, power, category, priority from moves.moves where id in ({ph})",
                        tuple(ids),
                    ).fetchall()
                    lv = dict(pairs)
                    for m in rows:
                        out["skills"].append(
                            {"id": m[0], "name": m[1], "power": m[2], "category": m[3],
                             "priority": m[4], "level": lv.get(m[0], 0)}
                        )
        except sqlite3.Error:
            pass
        finally:
            con.close()
        return out


    def manual_status_list(self, category: str = "", limit: int = 80) -> list[dict[str, str]]:
        """用手册数据库里的 effectDes（kind=2）列异常状态，比 seerapi 新。"""
        rows = self._manual_q(
            "effectDes",
            "select id, kinddes, desc, icon from effectDes where kind=2 order by id",
        )
        out: list[dict[str, str]] = []
        seen: set[str] = set()
        known = ("控制类", "弱化类", "附属类", "限制类", "增益类")
        for gid, name, desc, icon in rows:
            text = (desc or "").strip()
            if not name or name in seen:
                continue
            if "异常状态" not in text:
                continue
            seen.add(name)
            cats = [c for c in known if c in text]
            cat_text = "/".join(cats) if cats else "未分类"
            if category and not any(category in c for c in cats):
                continue
            out.append({
                "id": str(gid), "name": name, "category": cat_text,
                "desc": text, "icon": str(icon if icon is not None else ""),
            })
            if len(out) >= limit:
                break
        return out


    def status_icon_path(self, name: str) -> str:
        """异常状态的本地图标路径（需先同步/下载）。"""
        hit = [x for x in self.status_list(limit=200) if x["name"] == name]
        if not hit:
            return ""
        icon = str(hit[0].get("icon") or "")
        if not icon.isdigit():
            return ""
        path = os.path.join(self.manual_db_dir(), "icons", f"abnormal_{icon}.png")
        return path if os.path.isfile(path) else ""


    def status_icon_ids(self) -> list[int]:
        """所有异常状态的图标编号，用于批量预下载。"""
        ids = []
        for x in self.manual_status_list(limit=200):
            icon = str(x.get("icon") or "")
            if icon.isdigit():
                ids.append(int(icon))
        return sorted(set(ids))


    def status_list(self, category: str = "", limit: int = 60) -> list[dict[str, str]]:
        """异常状态清单：取 kind=2 全部条目，解析描述里的所有分类（可多分类）。"""
        structured = self.status_structured(category, limit)
        if structured:
            return structured
        manual = self.manual_status_list(category, limit)
        if manual:
            return manual
        import re as _re
        rows = self._q(
            "select id, name, desc from glossary_entry where kind=2 order by id"
        )
        out: list[dict[str, str]] = []
        for gid, name, desc in rows:
            text = (desc or "").strip()
            if "异常状态" not in text:
                continue          # 护盾/护罩这类不是异常状态
            known = ("控制类", "弱化类", "附属类", "限制类", "增益类")
            cats = [c for c in known if c in text]
            cat_text = "/".join(cats) if cats else "未分类"
            if category and not any(category in c for c in cats):
                continue
            out.append({"id": str(gid), "name": name, "category": cat_text, "desc": text})
            if len(out) >= limit:
                break
        return out


    def term(self, keyword: str) -> list[dict[str, str]]:
        keyword = (keyword or "").strip()
        if not keyword:
            return []
        out: list[dict[str, str]] = []
        for name, desc, kind in self._q(
            "select name, desc, kind from glossary_entry where name like ? or desc like ? limit 6",
            (f"%{keyword}%", f"%{keyword}%"),
        ):
            out.append({"name": name, "desc": desc or "", "kind": f"术语{kind}"})
        for (desc,) in self._q("select desc from soulmark where desc like ? limit 4", (f"%{keyword}%",)):
            out.append({"name": f"魂印效果（含「{keyword}」）", "desc": desc or "", "kind": "魂印"})
        return out


