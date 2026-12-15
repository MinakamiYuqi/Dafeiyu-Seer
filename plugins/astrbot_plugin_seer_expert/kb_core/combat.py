# -*- coding: utf-8 -*-
"""Type effectiveness matrix, speed/first-move tiers, and multi-channel damage."""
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


class CombatMixin:
    # ---- 属性克制系数（官方公式：单/双属性四种组合） --------------------------
    # ---- 克制问句自动解析：把「A打B几倍」直接算好，不依赖模型调工具 ----------
    # 常规属性（不含「王」）：「王」在玩家话里高频出现在「X王」俗称里
    # （龙王/火王/电王…），直接纳入会误判，所以走下面的兜底。
    TYPE_NAMES = ("草", "水", "火", "飞行", "电", "机械", "地面", "普通", "冰", "超能",
                  "战斗", "光", "暗影", "神秘", "龙", "圣灵", "次元", "远古",
                  "邪灵", "自然", "混沌", "神灵", "轮回", "虫", "虚空")


    # 「王」是真实属性（element_type 221，重生之翼/王·萨格罗斯/始皇帝·嬴政 等 6 只），
    # 有完整克制表（王→战斗·暗影·次元·邪灵 ×2；地面·神秘·自然→王 ×2）。
    # 规则：先用常规属性解析，**某侧解析为空**时才启用「王」兜底，
    # 这样「龙王/火王」不会被拆成「龙+王」，「王系/王打XX」仍能算。
    TYPE_FALLBACK = ("王",)


    # 算覆盖度时要从两侧剥离的"非属性字"：疑问词、量词、助词、套话
    _TYPE_WORDS = ("怎么样", "多少倍", "是几倍", "几倍", "一下", "请问", "属性", "技能",
                   "精灵", "攻击", "克制", "多少", "怎么", "什么", "如何", "倍", "系",
                   "打", "克", "碰", "遇", "的", "是", "了", "呢", "吗", "啊", "嘛",
                   "问", "算", "？", "?", "，", ",", "。", "、")


    # 注意：**不能**把「能」放进剥离表——「超能」会被剥成「超」，覆盖率归零，
    # 导致「王系打超能」这类问句被误判为非属性问句。

    def _greedy_types(self, s: str, fallback: bool = False) -> list[str]:
        """从一段文字里贪心匹配属性名（长名优先，跳过多余字）。

        fallback=True 时额外把「王」纳入候选（只在常规属性解析为空时使用）。
        """
        pool = list(self.TYPE_NAMES) + (list(self.TYPE_FALLBACK) if fallback else [])
        names = sorted(pool, key=len, reverse=True)
        out, i = [], 0
        while i < len(s):
            hit = None
            for n in names:
                if s.startswith(n, i):
                    hit = n
                    break
            if hit:
                if hit not in out:
                    out.append(hit)
                i += len(hit)
            else:
                i += 1
        return out


    def parse_type_query(self, msg: str) -> tuple[list[str], list[str]] | None:
        """从「自然圣灵打电几倍」这类问句里解析出 (攻击方属性, 防守方属性)。

        只在句子里出现「打/攻击/克/碰/遇」等动词时工作，失败返回 None。
        """
        txt = str(msg or "")
        if not txt:
            return None
        for sep in ("打", "攻击", "克制", "克", "碰", "遇"):
            if sep not in txt:
                continue
            left, _, right = txt.partition(sep)
            atk = self._greedy_types(left)[-2:]     # 取靠近动词的那 1~2 个
            dfd = self._greedy_types(right)[:2]
            if not atk:                              # 该侧没有常规属性 → 试「王」
                atk = self._greedy_types(left, fallback=True)[-2:]
            if not dfd:
                dfd = self._greedy_types(right, fallback=True)[:2]
            if atk and dfd:
                return atk, dfd
        return None


    def type_query_answer(self, msg: str) -> str:
        """给「A打B几倍」直接产出结论文本；不是克制问句时返回空串。

        前置排除：句中若出现**精灵名/俗称**（古龙、龙王、火王…），
        这些名字里的字正好是属性名单字（龙/王/火），强行解析会得出错误结论
        （例：「古龙打龙王」会被解成 龙→龙/王）。此时返回空串，
        交给模型用 seer_type_chart / seer_pet 查真实对象。
        """
        parsed = self.parse_type_query(msg)
        if not parsed:
            return ""
        # 用「覆盖度」判断这一侧到底是属性写法还是精灵名：
        #   战斗龙 → [战斗,龙]   = 3/3 = 100% → 属性写法
        #   冰暗影 → [冰,暗影]   = 3/3 = 100% → 属性写法
        #   古龙   → [龙]        = 1/2 =  50% → 有非属性字 → 是精灵名
        #   （「王」已从 TYPE_NAMES 剔除，所以「龙王」只剩 [龙] = 50% → 精灵名）
        txt = str(msg or "")
        for _sep in ("打", "攻击", "克制", "克", "碰", "遇"):
            if _sep in txt:
                _l, _, _r = txt.partition(_sep)
                break
        else:
            return ""
        def _cov(side, types):
            for _w in sorted(self._TYPE_WORDS, key=len, reverse=True):
                side = side.replace(_w, "")
            if not side:
                return 1.0
            used = 0
            tmp = side
            for t in sorted(types, key=len, reverse=True):
                if t in tmp:
                    used += len(t)
                    tmp = tmp.replace(t, "", 1)
            return used / len(side)
        if _cov(_l, parsed[0]) < 0.8 or _cov(_r, parsed[1]) < 0.8:
            return ""   # 这一侧掺了非属性字 → 当精灵名处理，交给工具查
        atk, dfd = parsed
        try:
            detail = self.type_multiplier_detail(atk, dfd, "seer", 0.0)
        except Exception:
            return ""
        mult = detail.get("mult")
        if mult is None:
            return ""
        pairs = detail.get("pairs") or []
        lines = [
            f"【本条是克制计算·已由系统按官方公式算好，直接采信，不要凭记忆改口】",
            f"{'/'.join(atk)} → {'/'.join(dfd)} = **×{mult}**"
            + ("（完全免疫）" if mult == 0 else ""),
            "拆解：" + "｜".join(f"{a}→{d} ×{m:g}" for a, d, m in pairs),
        ]
        vals = [m for _, _, m in pairs]
        if len(vals) == 1:
            lines.append("单属性技能 → 单属性：查表直接取用。")
        elif len(vals) == 2:
            if vals[0] == 2 and vals[1] == 2:
                lines.append("**双2特例：两项都是 ×2 → 相加得 ×4（不除以2）**。"
                             "这是最容易被凭记忆答成 ×2 的地方。")
            elif 0 in vals:
                lines.append(f"含免疫(×0) → 相加 ÷4 = ×{mult}")
            else:
                lines.append(f"一般情况 → 相加 ÷2 = ×{mult}")
        else:
            cs = detail.get("contribs") or []
            lines.append(
                "双属性技能 → 双属性：拆**防守方**，各自按「双→单」算出后再平均"
                + ("（各系结算：" + "、".join(f"×{c}" for c in cs) + "）" if cs else "")
            )
        if detail.get("missing"):
            lines.append("⚠ 库中缺这些关系：" + "、".join(detail["missing"]))
        return "\n".join(lines)


    def type_mult(self, atk_ids, def_ids) -> dict[str, Any]:
        """按官方公式计算克制系数。atk_ids / def_ids：属性 id 列表（1 或 2 个）。

        规则（务必区分四种组合，别混）：
          单→单：查表直接用
          双→单：拆**攻击方**，两系数组合（双2得a+b；含0得(a+b)/4；其他(a+b)/2）
          单→双：拆**防守方**，同样三分类
          双→双：拆**防守方**，分别算出「双→单」的系数1、系数2，最后 (c1+c2)/2（不再分类）
        返回 {"mult", "steps", "atk", "def"}
        """
        def raw(s, t):
            r = self._q(
                "select multiple from elementtyperelationorm where source_id=? and target_id=?",
                (s, t),
            )
            return float(r[0][0]) if r else None

        def combine(a, b, tag=""):
            """两系数三分类：双2→a+b；含0→(a+b)/4；其他→(a+b)/2"""
            if a is None or b is None:
                return None, f"{tag}查表缺关系"
            if a == 2 and b == 2:
                return a + b, f"{tag}双2 → ({a:g}+{b:g})÷1={a + b:g}"
            if a == 0 or b == 0:
                return (a + b) / 4, f"{tag}含0 → ({a:g}+{b:g})÷4={(a + b) / 4:g}"
            return (a + b) / 2, f"{tag}其他 → ({a:g}+{b:g})÷2={(a + b) / 2:g}"

        atk = [int(x) for x in (atk_ids or []) if x is not None]
        dfn = [int(x) for x in (def_ids or []) if x is not None]
        out: dict[str, Any] = {"mult": None, "steps": [], "atk": atk, "def": dfn}
        if not atk or not dfn:
            out["steps"].append("属性为空，无法计算")
            return out

        # 单 → 单
        if len(atk) == 1 and len(dfn) == 1:
            v = raw(atk[0], dfn[0])
            out["mult"] = v
            out["steps"].append(f"单→单：直接查表 = {v}")
            return out

        # 双 → 单（拆攻击方）
        if len(atk) == 2 and len(dfn) == 1:
            v, why = combine(raw(atk[0], dfn[0]), raw(atk[1], dfn[0]), "双→单 ")
            out["mult"] = v
            out["steps"].append(why)
            return out

        # 单 → 双（拆防守方，仍是三分类，不是平均！）
        if len(atk) == 1 and len(dfn) == 2:
            v, why = combine(raw(atk[0], dfn[0]), raw(atk[0], dfn[1]), "单→双 ")
            out["mult"] = v
            out["steps"].append(why)
            return out

        # 双 → 双（拆防守方，先各算「双→单」，再平均，不再分类）
        c1, w1 = combine(raw(atk[0], dfn[0]), raw(atk[1], dfn[0]), f"打{dfn[0]} ")
        c2, w2 = combine(raw(atk[0], dfn[1]), raw(atk[1], dfn[1]), f"打{dfn[1]} ")
        out["steps"].extend([w1, w2])
        if c1 is None or c2 is None:
            out["steps"].append("存在查表缺失，无法给出最终系数")
            return out
        out["mult"] = (c1 + c2) / 2
        out["steps"].append(
            f"双→双 → ({c1:g}+{c2:g})÷2 = {out['mult']:g}（拆防守方，不再分类）"
        )
        return out


    # ---- 最优系别（官方 #489）--------------------------------------------
    # 规则来源：kb.facts「最优系别·候选集合到底怎么构成」等 3 条（2026-10-31 玩家核定）
    #
    # 候选集合：
    #   攻击方视角 = 对手在场精灵 + 对方上只在场精灵，每只展开成「组合 + 各子系别」
    #                → 双对手共 6 个候选，取克制系数**最高**
    #   受击方视角 = 自身系别的「组合 + 各子系别」= 3 个候选，取**最低**
    #                （受击方向不把对方上个精灵纳入候选）
    #
    # 关键：组合本身必须进候选。单系攻击方有 98 例「组合倍率 > max(子系别)」，
    #       例：虚空→神秘/战斗：组合 4.0，子系别 (2.0, 2.0)。
    #       漏掉组合会导致攻击方选不到最大值、受击方漏掉该避开的值。
    def type_expand_candidates(self, types: list[str]) -> list[list[str]]:
        """把一组系别展开成候选：组合本身 + 各子系别。

        输入 ['神秘','战斗'] → [['神秘/战斗'], ['神秘'], ['战斗']]
        输入 ['神秘']       → [['神秘']]
        """
        ts = [t for t in (types or []) if t]
        if not ts:
            return []
        out: list[list[str]] = []
        if len(ts) >= 2:
            out.append(list(ts[:2]))          # 组合本身
            for t in ts[:2]:
                out.append([t])                # 各子系别
        else:
            out.append([ts[0]])
        return out


    def optimal_type_mult(
        self,
        atk_types: list[str],
        groups: list[list[str]],
        pick: str = "max",
    ) -> dict[str, Any]:
        """最优系别克制计算。

        Args:
            atk_types: 攻击方（技能）系别，如 ['自然','圣灵']
            groups:    候选来源，每个元素是一组系别（会展开成组合+子系别），
                       如 [['机械','草'], ['混沌','战斗']] → 6 个候选
            pick:      'max'（攻击方视角）/ 'min'（受击方视角）

        返回 {"mult", "pick", "candidates":[{types,mult}], "chosen", "steps"}
        """
        atk = [str(x) for x in (atk_types or []) if x]
        if not atk or not groups:
            return {"mult": None, "pick": pick, "candidates": [], "chosen": None,
                    "steps": ["参数为空"]}
        cands: list[dict[str, Any]] = []
        for g in groups:
            for cand in self.type_expand_candidates(list(g)):
                ids = [self._type_id(c) for c in cand]
                if any(i is None for i in ids):
                    continue
                atk_ids = [self._type_id(a) for a in atk]
                if any(i is None for i in atk_ids):
                    continue
                r = self.type_mult(atk_ids, ids)
                if r.get("mult") is None:
                    continue
                cands.append({"types": "/".join(cand), "mult": r["mult"]})
        if not cands:
            return {"mult": None, "pick": pick, "candidates": [], "chosen": None,
                    "steps": ["候选取值为空"]}
        key = (lambda c: c["mult"]) if pick == "max" else (lambda c: -c["mult"])
        chosen = sorted(cands, key=key, reverse=True)[0] if pick == "max" else sorted(cands, key=lambda c: c["mult"])[0]
        steps = [f"{'/'.join(atk)} 视角，候选 {len(cands)} 个，取{'最高' if pick=='max' else '最低'}："]
        steps += [f"  {c['types']} → ×{c['mult']:g}" for c in cands]
        steps.append(f"选定 {chosen['types']} → ×{chosen['mult']:g}")
        return {"mult": chosen["mult"], "pick": pick, "candidates": cands,
                "chosen": chosen["types"], "steps": steps}


    def _type_id(self, name: str):
        """系别名（含双属性写法「A/B」「A·B」）→ element_type_combination/element_type 的 id。"""
        nm = str(name or "").strip()
        if not nm:
            return None
        for sep in ("/", "·", "／"):
            if sep in nm:
                parts = [p.strip() for p in nm.split(sep) if p.strip()]
                if len(parts) == 2:
                    row = self._q(
                        "select id from element_type_combination where name=?",
                        (f"{parts[0]}/{parts[1]}",),
                    ) or self._q(
                        "select id from element_type_combination where name=?",
                        (f"{parts[1]}/{parts[0]}",),
                    )
                    if row:
                        return int(row[0][0])
                nm = parts[0] if parts else nm
        row = self._q("select id from element_type where name=?", (nm,))
        return int(row[0][0]) if row else None


    # ────────────────────────────────────────────────────────────
    # 语义层：dmg_view —— 伤害计算的唯一判定源
    #
    # 2026-11-03 合并 bot(seer_damage 31 参数) 与 CLI(cmd_dmg 13 参数) 时的取舍：
    #   · 合并等价参数：add_pct+general_add_pct、reduce_pct+general_reduce_pct、
    #     flat_damage+flat_segments、percent_damage+percent_segments、
    #     crit_reduce_pct+flat_reduce+percent_reduce → resist
    #   · extra_add_pct+extra_add_segments  → extra_add（逗号分隔，连乘）
    #   · random_factor → random（档位语义，防「0.85」重演）
    #   · 新增 power_boost：威力加成必须单独一条通道，否则会绕开
    #     「变威力技能吃不到单属性加成」这条规则
    # 31 → 25 个参数。
    #
    # 增伤/减伤归类（玩家确认）：
    #   强袭/精神  → 额外增伤（二者互斥，合并一个乘区）→ extra_add
    #   傲视/技能额外+100% → 额外增伤 → extra_add（逗号续接）
    #   强能/绝命/爆伤（二代宝石） → 通用增伤 → general_add
    #   坚伤 → 额外减伤 → extra_reduce（多个连乘）
    #   冰霜等威力+N% → power_boost
    # ────────────────────────────────────────────────────────────
    DMG_FLOAT_MIN = 217           # 浮动下限分子（分母固定 255）


    DMG_FLOAT_MAX = 255


    DMG_FLOAT_LEVELS = 39         # 217~255 共 39 个离散档，每档 1/39


    # ══════════════════════════════════════════════════════════════
    # 先手权判定（2026-11-10）
    #
    # 规则（kb.facts 原文）：
    #   P4 先手权判定 = 必先 > 先制等级 > 速度
    #   · 必先：技能/效果写明"必定先手"的，压过一切
    #   · 先制等级：高者先手；等级相同才比速度
    #   · 速度：高者先手
    #   · 双方都相同 → 随机（挑战方略优，但实测有随机）
    #
    # ⚠ 容易错的：先制等级是**每回合**的，Buff 只管"下 N 回合"。
    #   例：丧月之夜给「下2回合先制+2」，那 T2/T3 有、T4 就没了。
    #   所以每次判定都要重新算双方当前的先制等级，不能沿用上一回合。
    # ══════════════════════════════════════════════════════════════

    def speed_order(self, left_name: str = "左方", left_spd: int = 0,
                    left_pri: int = 0, left_must_first: bool = False,
                    right_name: str = "右方", right_spd: int = 0,
                    right_pri: int = 0, right_must_first: bool = False,
                    left_rank: int = 0, right_rank: int = 0,
                    tie_winner: str = "") -> dict:
        """判定本回合谁先手。必先等级 > 必先 > 先制等级 > 速度。

        返回 {first, reason, layer, left, right}
          layer ∈ {"必先等级", "必先同级", "必先", "先制", "速度", "相同"}

        ★ 2026-11-10：必先从布尔升级成【等级】（kb.first_move_rank）。
           依据「必先种类与优先级」表：11 级，rank 1 最高、11 最低。
           同 rank 时按规则③——由房主（开房方）先手，用 tie_winner 指定。

        口径（表下 6 条规则，已录 kb.first_move_rule）：
          ① 必先无视双方任何先制与速度
          ② 11 级优先级，数字越小越优先
          ③ 同级 → 房主先手（tie_winner）
          ④ 嗑药/切换等弃权操作不令必先生效
          ⑤ 次数必先仅在出手时消耗（被控可「生效但不消耗」）
          ⑥ 「竭血残蝶/白帝托孤/钢铁熔炉」是次数必先；
             「天幕威仪/始祖之光」可令属性技能必先

        兼容：双方都 must_first 且都没给 rank 时，退回先制/速度比较（原行为）。
        """
        def _i(v):
            try:
                return int(v or 0)
            except (TypeError, ValueError):
                return 0

        lspd, rspd = _i(left_spd), _i(right_spd)
        lpri, rpri = _i(left_pri), _i(right_pri)
        lrank, rrank = _i(left_rank), _i(right_rank)
        # rank>0 视为必先；布尔 must_first 也视为必先（但无等级）
        lf = bool(left_must_first) or lrank > 0
        rf = bool(right_must_first) or rrank > 0
        base = {
            "left": {"name": left_name, "spd": lspd, "pri": lpri,
                     "must_first": lf, "rank": lrank},
            "right": {"name": right_name, "spd": rspd, "pri": rpri,
                      "must_first": rf, "rank": rrank},
        }

        # ① 必先（含等级判定）
        if lf and not rf:
            extra = f"（必先 rank {lrank}）" if lrank > 0 else ""
            return {**base, "first": "left", "layer": "必先",
                    "reason": f"{left_name} 有「必定先手」{extra}，压过一切"}
        if rf and not lf:
            extra = f"（必先 rank {rrank}）" if rrank > 0 else ""
            return {**base, "first": "right", "layer": "必先",
                    "reason": f"{right_name} 有「必定先手」{extra}，压过一切"}
        if lf and rf and (lrank > 0 or rrank > 0):
            # 双方都必先，且至少一方有等级
            if lrank > 0 and rrank > 0:
                if lrank != rrank:
                    who = "left" if lrank < rrank else "right"
                    nm = left_name if who == "left" else right_name
                    return {**base, "first": who, "layer": "必先等级",
                            "reason": f"双方必先：rank {lrank} vs {rrank}，"
                                      f"数字小的优先 → {nm} 先手"}
                tw = str(tie_winner or "").strip().lower()
                specified = tw in ("left", "l", "right", "r", "左", "右")
                who = "right" if tw in ("right", "r", "右") else "left"
                nm = left_name if who == "left" else right_name
                if specified:
                    reason = (f"双方必先同为 rank {lrank} → 按规则③由【房主】先手，"
                              f"房主指定为 {nm} → {nm} 先手")
                else:
                    reason = (f"双方必先同为 rank {lrank} → 按规则③应由【房主】先手，"
                              f"但没说明谁是房主；暂按「左方=房主」判给 {nm}，"
                              f"房主若在另一边结果就反过来")
                return {**base, "first": who, "layer": "必先同级",
                        "tie_specified": specified, "reason": reason}
            # 一方有明确等级、另一方只有布尔必先 → 有等级的赢（布尔视为未知等级）
            who = "left" if lrank > 0 else "right"
            nm = left_name if who == "left" else right_name
            rk = lrank if who == "left" else rrank
            return {**base, "first": who, "layer": "必先等级",
                    "reason": f"{nm} 有明确必先等级 rank {rk}，对方只确认「必先」无等级"}
        # 双方必先但都没有等级 → 退回先制/速度（原行为）

        # ② 先制等级
        if lpri != rpri:
            who = "left" if lpri > rpri else "right"
            nm = left_name if who == "left" else right_name
            return {**base, "first": who, "layer": "先制",
                    "reason": f"先制等级 {lpri} vs {rpri}，{nm} 更高"}

        # ③ 速度
        if lspd != rspd:
            who = "left" if lspd > rspd else "right"
            nm = left_name if who == "left" else right_name
            return {**base, "first": who, "layer": "速度",
                    "reason": f"先制等级都是 {lpri}，比速度 {lspd} vs {rspd}，{nm} 更快"}

        # ④ 全同
        return {**base, "first": "random", "layer": "相同",
                "reason": f"先制 {lpri}、速度 {lspd} 都相同 → 随机决定（挑战方略占优）"}


    # ══════════════════════════════════════════════════════════════
    # 必先等级查询（2026-11-10，数据源：用户提供的「必先种类与优先级」表）
    #
    # 22 条实例 + 11 级 + 6 条规则，全部在 kb：
    #   first_move_rank(rank, pet, move, effect_id, scope, kind, note, desc)
    #   first_move_rule(rid, rule)
    #
    # ★ effect_id 是【手册 manual_db/skill_effect.db】的 id，
    #   **不是** seerapi 的 skill_effect_in_use.id —— 两套编号完全不通。
    #   拿 seerapi 去对会全错位（实测 20 条无一命中）。
    # ══════════════════════════════════════════════════════════════

    def first_move_of_pet(self, name: str = "") -> dict:
        """列出某只精灵所有「必定先手」类技能，并尽量给出等级。

        ★ 2026-11-10：解决「表里没有、但同代码复用」的问题。
          表只人工收录了 22 条（精灵+技能），但同一个效果模板被多个技能共用：
            effect_id 1310 → 夜洛乌泽(混沌布莱克) / 神羽逆卷(擎空·凡尔斯)
                            / 无情魔瞳斩(混沌伊洛维奇) / 狂雷奔袭(暴乱·格劳瑞)
          所以只要拿到技能的 effect_id，就能反查「这招和表里那条是同一个代码」，
          等级直接继承，不用逐条人工录。

        ★ 关键对应关系（今天纠正过一次）：
            seerapi.skill_effect_in_use.effect_id  ↔  手册 skill_effect.id
          两边范围都是 1~2621。**不是** skill_effect_in_use.id（那是实例号，
          和手册 id 撞号但含义不同，按它去比会全错位）。

        返回 {"ok", "pet_id", "pet", "items":[{move, skill_id, effect_id, rank,
              kind, note, via}]}
          via ∈ {"template"=模板命中表里的 effect_id, "text"=文本判为必先但等级未收录}
        """
        kw = (name or "").strip()
        pid = None
        if kw:
            pid = self.alias_lookup(kw)
            if not pid:
                cand = self.find_pets(kw, limit=1)
                if cand:
                    pid = cand[0][0]
        if not pid:
            return {"ok": False, "pet_id": 0, "pet": kw, "items": []}

        prow = self._q("select name from pet where id=?", (pid,))
        pname = prow[0][0] if prow else kw

        # 表里已知的模板 → rank
        known = {}
        for r in self._kb.execute(
            "select effect_id, rank, kind, note from first_move_rank where effect_id is not null"
        ):
            known.setdefault(int(r[0]), (r[1], r[2], r[3]))

        rows = self._q(
            """select s.id, s.name, u.effect_id, u.info
               from skillinpetorm l
               join skill s on s.id = l.skill_id
               left join skilleffectlink sl on sl.skill_id = s.id
               left join skill_effect_in_use u on u.id = sl.effect_in_use_id
               where l.pet_id = ?""",
            (pid,),
        )

        items = []
        seen = set()
        for sid, sname, eid, info in rows:
            txt = (info or "")
            hit_tpl = int(eid) in known if eid is not None else False
            hit_txt = ("必定先手" in txt) or ("必定先出手" in txt)
            if not hit_tpl and not hit_txt:
                continue
            key = (sid, eid)
            if key in seen:
                continue
            seen.add(key)
            if hit_tpl:
                rk, kind, note = known[int(eid)]
                items.append({"move": sname, "skill_id": sid, "effect_id": int(eid),
                              "rank": rk, "kind": kind, "note": note, "via": "template"})
            else:
                items.append({"move": sname, "skill_id": sid,
                              "effect_id": int(eid) if eid is not None else None,
                              "rank": 0, "kind": "", "note": "",
                              "via": "text"})
        # 有等级的排前面，同等级按技能名
        items.sort(key=lambda x: (x["rank"] == 0, x["rank"], x["move"]))
        return {"ok": bool(items), "pet_id": pid, "pet": pname, "items": items}


    def first_move_resolve(self, name: str = "", move: str = "",
                           explicit_rank: int = 0) -> dict:
        """给 seer_speed 用：把「精灵名/外号/技能名」直接解析成必先等级。

        ★ 2026-11-10（鱼片指出设计问题后改的）：
          原来要先调 seer_first_move 查 rank、再手动传给 seer_speed，
          等于让模型在两次调用之间搬运一个数字——查到了忘传、或者填错侧，
          都会静默变成「按速度判」，而速度恰好可能给出相反答案。
          现在改成 speed 内部自己解析：名字进来，等级出来。

        优先级：explicit_rank（调用方明确给）> 技能名 > 精灵名/外号。

        返回：
          rank        0=没有必先；>0 为 1~11
          matched_by  "explicit" / "move" / "pet" / ""
          item        命中的那条记录（可能为 None）
          candidates  同名多条时的候选（供提示「你这只精灵有多个必先技能」）
          hint        给人看的说明，直接塞进输出
        """
        def _i(v):
            try:
                return int(v or 0)
            except (TypeError, ValueError):
                return 0

        rk = _i(explicit_rank)
        if rk > 0:
            return {"rank": rk, "matched_by": "explicit", "item": None,
                    "candidates": [], "hint": f"调用方指定 rank {rk}"}

        mv = (move or "").strip()
        nm = (name or "").strip()

        def _rows_by_move(term, exact=False):
            if not term:
                return []
            op = "=" if exact else "like"
            val = term if exact else f"%{term}%"
            return self._kb.execute(
                f"""select rank, pet, move, effect_id, scope, kind, note, desc
                    from first_move_rank where move {op} ? order by rank""",
                (val,),
            ).fetchall()

        def _rows_by_pet(term):
            if not term:
                return []
            return self._kb.execute(
                """select rank, pet, move, effect_id, scope, kind, note, desc
                   from first_move_rank where pet like ? or ? like '%'||pet||'%'
                   order by rank""",
                (f"%{term}%", term),
            ).fetchall()

        def _pack(rows, by):
            items = [
                {"rank": r[0], "pet": r[1], "move": r[2], "effect_id": r[3],
                 "scope": r[4], "kind": r[5], "note": r[6], "desc": r[7]}
                for r in rows
            ]
            best = items[0]
            hint = f"{best['pet']}·{best['move']} → rank {best['rank']}（{best['kind']}必先）"
            if len(items) > 1:
                others = "、".join(f"{i['pet']}·{i['move']}(rank {i['rank']})"
                                   for i in items[1:4])
                hint += f"；另有同关键词 {len(items) - 1} 条：{others}"
            return {"rank": best["rank"], "matched_by": by, "item": best,
                    "candidates": items, "hint": hint}

        # ① 按技能名
        rows = _rows_by_move(mv, exact=True) or _rows_by_move(mv)
        if rows:
            return _pack(rows, "move")

        # ② 按精灵名（含外号）
        rows = _rows_by_pet(nm)
        if not rows and nm:
            target = nm
            pid = self.alias_lookup(nm)
            if pid:
                r = self._q("select name from pet where id=?", (pid,))
                if r:
                    target = r[0][0]
            else:
                cand = self.find_pets(nm, limit=1)
                if cand:
                    target = cand[0][1]
            if target != nm:
                rows = _rows_by_pet(target)
        if rows:
            return _pack(rows, "pet")

        # ③ 表里没有 → 扫这只精灵的技能：复用表内模板的继承等级，纯文本判定的给最低档
        if nm:
            fm = self.first_move_of_pet(nm)
            tmpl = [x for x in fm.get("items", []) if x["via"] == "template" and x["rank"]]
            if tmpl:
                b = tmpl[0]
                hint = (f"{fm['pet']}·{b['move']} → rank {b['rank']}"
                        f"（{b['kind']}必先；本招与表内同名效果共用模板 {b['effect_id']}）")
                item = {"rank": b["rank"], "pet": fm["pet"], "move": b["move"],
                        "effect_id": b["effect_id"], "scope": "技能",
                        "kind": b["kind"], "note": b["note"], "desc": ""}
                return {"rank": b["rank"], "matched_by": "template", "item": item,
                        "candidates": fm["items"], "hint": hint}
            txt = [x for x in fm.get("items", []) if x["via"] == "text"]
            if txt:
                b = txt[0]
                hint = (f"{fm['pet']}·{b['move']} 按效果文本判定为「必定先手」，"
                        f"但等级未收录 → 按最低档 rank 99 处理")
                item = {"rank": 0, "pet": fm["pet"], "move": b["move"],
                        "effect_id": b["effect_id"], "scope": "技能",
                        "kind": "", "note": "", "desc": ""}
                return {"rank": 99, "matched_by": "text", "item": item,
                        "candidates": fm["items"], "hint": hint}

        return {"rank": 0, "matched_by": "", "item": None,
                "candidates": [], "hint": ""}


    def first_move_lookup(self, keyword: str = "") -> dict:
        """按精灵名/外号/技能名/描述关键词查必先等级。

        ★ 2026-11-10：支持外号——表里存的是正式名（光之惩戒·英卡洛斯），
          而群里问的是「光螳螂」「表姐」。所以查不到时自动过一遍别名解析：
            ① pet_alias 精确（表姐 → #3512）
            ② find_pets 模糊取第一个候选
          解析到了就用正式名重查一次。
          实测不解析会直接漏：查「螳螂」「表姐」都是 0 条。

        返回 {"ok", "keyword", "resolved", "items":[{...}], "rules":[...]}
        """
        kw = (keyword or "").strip()

        def _query(term: str):
            return self._kb.execute(
                """select rank, pet, move, effect_id, scope, kind, note, desc
                   from first_move_rank
                   where ? = '' or pet like ? or move like ? or desc like ?
                   order by rank, pet""",
                (term, f"%{term}%", f"%{term}%", f"%{term}%"),
            ).fetchall()

        rows = _query(kw)
        resolved = ""
        if not rows and kw:
            # 外号 → 正式名
            pid = self.alias_lookup(kw)
            name = ""
            if pid:
                r = self._q("select name from pet where id=?", (pid,))
                name = r[0][0] if r else ""
            else:
                cand = self.find_pets(kw, limit=1)
                if cand:
                    pid, name = cand[0][0], cand[0][1]
            if name:
                rows = _query(name)
                if rows:
                    resolved = name

        items = [
            {"rank": r[0], "pet": r[1], "move": r[2], "effect_id": r[3],
             "scope": r[4], "kind": r[5], "note": r[6], "desc": r[7]}
            for r in rows
        ]
        rules = [r[0] for r in self._kb.execute(
            "select rule from first_move_rule order by rid"
        )]
        return {"ok": bool(items), "keyword": kw, "resolved": resolved,
                "items": items, "rules": rules}


    # ══════════════════════════════════════════════════════════════
    # 百分比伤害 / 吸取 口径固化（2026-11-10）
    #
    # 为什么单独做：`_parse_segments` 只吃 "0.333,0.333" 这种逗号分隔的 float，
    # 玩家和模型说的「1/3 粉」「吸一口六分之一」它都不认；而 `dmg_view` 有 20+
    # 参数，LLM 填不准。推演场景实际只需要【比例 → 实扣多少 → 回多少】这一小块。
    #
    # 口径全部来自 kb.facts 的原文（不是猜的）：
    #   · 粉/吸取按【对手】最大体力算，不是施法者的
    #   · 都要 ×(1-抗性)，满抗性 35% → ×0.65
    #   · 吸取 = 扣对手等量 + 自己回等量，回血量也按折算后的算
    #   · 比例吸取属于百分比伤害 → 会被「免疫百分比伤害」挡掉
    #   · 真伤不吃抗性、不吃减伤
    # ══════════════════════════════════════════════════════════════

    RATIO_WORDS = {
        "三分之一": "1/3", "三分一": "1/3", "1/3": "1/3",
        "六分之一": "1/6", "六分一": "1/6", "1/6": "1/6",
        "四分之一": "1/4", "四分之一": "1/4", "1/4": "1/4",
        "二分之一": "1/2", "一半": "1/2", "半血": "1/2", "1/2": "1/2",
        "五分一": "1/5", "1/5": "1/5",
        "八分之一": "1/8", "1/8": "1/8",
    }


    @staticmethod
    def parse_ratio(raw) -> float | None:
        """把「1/3」「三分之一」「33%」「0.3333」都解析成 0.3333。

        返回 None 表示认不出来（调用方给提示，别默默当 0）。
        """
        s = str(raw or "").strip().replace("％", "%")
        if not s:
            return None
        for w, r in CombatMixin.RATIO_WORDS.items():
            if s == w:
                s = r
                break
        if "/" in s:
            a, _, b = s.partition("/")
            try:
                a, b = float(a), float(b)
                return a / b if b else None
            except ValueError:
                return None
        if s.endswith("%"):
            try:
                return float(s[:-1]) / 100.0
            except ValueError:
                return None
        try:
            v = float(s)
        except ValueError:
            return None
        # >1 当百分数（"33"→0.33）
        return v / 100.0 if v > 1 else v


    def pct_calc(self, target_max_hp: int, ratio="1/3", segments: int = 1,
                 resist: int = 35, kind: str = "pct",
                 caster_cur_hp: int = 0, caster_max_hp: int = 0) -> dict:
        """算百分比伤害 / 吸取 / 固定伤害 / 真实伤害的实际数值。

        取整口径（kb.facts 原文，别合并两步）：
          ① 量 = floor(最大体力 × 系数 × 翻倍系数)
          ② 实扣 = 量 − floor(量 × 抗性)
        例：H=1000 的 1/3 → floor(333.33)=333 → 333−floor(116.55)=333−116=217
            跳过①直接拿 333.33 过抗会得 216，差 1 点。

        Args:
            target_max_hp: **对手**最大体力（粉和吸取都按这个算，不是施法者的）。
            ratio: 比例，吃「1/3」「三分之一」「33%」「0.33」四种写法。
                   kind="true" 时按【绝对值点数】解释（如 "50" = 50 点真伤）。
            segments: 几段。神罡 + 魂印同时点触发就是 2 段。
            resist: 抗性百分比，满抗性 35。真伤忽略。
            kind: pct=百分比 / drain=吸取(扣对手+回自己) / fixed=固定伤害 / true=真实伤害
            caster_cur_hp / caster_max_hp: ★ **只用来判「吸取时是否低于半血翻倍」**，
                **不参与计算基数**。基数永远是 target_max_hp（对手最大体力）。
                技能写「吸取对手最大体力1/3」→ 基数是对手**最大**体力，
                跟对手当前剩多少血无关。

        返回 {ok, ratio, per_segment, segments, total_dealt, healed, doubled, detail, base_from}
        """
        import math as _m

        try:
            hp = int(target_max_hp or 0)
        except (TypeError, ValueError):
            hp = 0
        if hp <= 0:
            return {"ok": False, "error": "要给对手最大体力（target_max_hp > 0）"}

        kd = str(kind or "pct").strip().lower()
        n = max(1, int(segments or 1))
        try:
            rz = max(0, min(100, int(resist if resist is not None else 35)))
        except (TypeError, ValueError):
            rz = 35
        if kd == "true":
            rz = 0

        # ① 先定每一段的「原始量」
        #
        #   支持三种写法：
        #     ratio="1/3"            + segments=2      → 两段同比例
        #     ratio="1/3,1/6"                          → 两段不同比例（神罡 1/3 + 魂印 1/6）
        #     ratio="1/3" + segments=1 & kind=drain    → 单段吸取
        #
        #   ★ 多段必须**逐段各自取整、各自过抗**，不能合并后过一次抗。
        #     facts 原文：三段各 2 点固伤过 35% → 每段 floor(0.7)=0 → 各 2 → 合计 6；
        #     合并成 6 点则 floor(2.1)=2 → 只剩 4。
        #     1/3 粉两段：分别 217+217=434；合并 433。
        raw_segs: list[float] = []
        if kd in ("true", "fixed"):
            # 绝对值点数（"2"=2点），不能走 parse_ratio（会把 "2" 当 2%）
            try:
                amt_point = int(float(str(ratio).strip()))
            except (TypeError, ValueError):
                return {"ok": False,
                        "error": f"{kd} 要给点数（如 2 或 50），收到 {ratio!r}"}
            raw_segs = [float(amt_point)] * n
            ratio_desc = f"{amt_point}点"
        else:
            parts = [x.strip() for x in str(ratio).replace("，", ",").split(",") if x.strip()]
            vals: list[float] = []
            for part in parts:
                rv = self.parse_ratio(part)
                if rv is None:
                    return {"ok": False,
                            "error": f"比例「{part}」没认出来，可写 1/3、三分之一、33%、0.33"}
                vals.append(rv)
            if not vals:
                return {"ok": False, "error": "比例不能为空"}
            # 逗号给了几段就按几段；只给一个就复制 segments 份
            if len(vals) > 1:
                raw_segs = [hp * v for v in vals]
                n = len(vals)
            else:
                raw_segs = [hp * vals[0]] * n
            ratio_desc = ",".join(parts)

        # 吸取：先判半血 → 翻倍作用在每段「量」上，再 floor
        doubled = False
        note = ""
        if kd == "drain":
            try:
                cur = int(caster_cur_hp or 0)
                mx = int(caster_max_hp or 0)
            except (TypeError, ValueError):
                cur = mx = 0
            if cur > 0 and mx > 0 and cur < mx / 2:
                doubled = True
                raw_segs = [x * 2 for x in raw_segs]
                note = f"施法者 {cur}/{mx} = {cur/mx:.0%} < 50% → 吸取翻倍（每段量先×2 再取整）"
            elif cur > 0 and mx > 0:
                note = f"施法者 {cur}/{mx} = {cur/mx:.0%} ≥ 50% → 不翻倍"

        # ② 逐段：量 floor → 抗性 floor → 相减
        ############################################################
        # ★ 2026-11-10 修正浮点误差：抗性扣除必须用【整数运算】
        #
        #   原来写 `int(math.floor(amt * (rz / 100.0)))`，
        #   但 360 * 0.35 在浮点下是 125.99999999999999 → floor 得 125，
        #   而正确值是 360*35//100 = 126。差 1 点。
        #
        #   赛尔游戏里是整数运算，所以这里必须 `amt * rz // 100`。
        #   实测出处：战刀掉命斩那条 facts 写「360 过抗 → 234」（=360-126），
        #   用浮点会算出 235，与实测口径差 1。
        ############################################################
        detail: list[dict] = []
        total = 0
        for raw in raw_segs:
            amt = int(_m.floor(raw))
            cut = amt * rz // 100          # 整数运算，不用浮点
            per = amt - cut
            total += per
            detail.append({"raw": round(raw, 2), "amount": amt,
                           "resist_cut": cut, "actual": per})

        # ★ 2026-11-10（鱼片纠正）：吸取的**恢复量不过抗**。
        #
        #   扣对手的那部分走粉伤通道，要过抗性（上面 detail 里的 actual）；
        #   但**自己回的血等于吸取的量本身**，不折算。
        #
        #   例：吸收对手 1165 最大体力的 1/3
        #       量 = floor(388.33) = 388
        #       扣对手 = 388 − floor(388×35%) = 388 − 135 = 253
        #       自己回 = 388（不是 253）
        #
        #   依据：[王·荒合归心]「附加对手最大体力1/3百分比伤害，未击败则恢复自身等量体力」
        #         ——「等量」等于 1/3 那个量，不是过抗后的实际扣血。
        heal_amount = sum(d["amount"] for d in detail) if kd == "drain" else 0

        return {
            "ok": True,
            "kind": kd,
            "ratio": ratio_desc,
            "target_max_hp": hp,
            # ★ 明确写清基数来源，防止把「对手当前血量」当成基数
            "base_from": f"对手最大体力 {hp}（不是当前血量，也不是施法者体力）",
            "segments": n,
            "detail": detail,
            "per_segment": detail[0]["actual"] if detail else 0,
            "amount": detail[0]["amount"] if detail else 0,
            "resist_cut": detail[0]["resist_cut"] if detail else 0,
            "raw": detail[0]["raw"] if detail else 0,
            "total_dealt": total,
            "healed": heal_amount,
            "heal_note": ("恢复量取吸取的量本身（不过抗）" if kd == "drain" and heal_amount != total else ""),
            "resist": rz,
            "doubled": doubled,
            "note": note,
        }


    @staticmethod
    def _parse_segments_checked(raw: Any, *, percent_mode: bool = False):
        """解析逗号分隔的分段系数，并把「认不出的段」原样带出来。

        返回 (values, bad)：
            values  解析成功的 float 列表（坏段不会混进来）
            bad     认不出的原始片段（空列表 = 全部认出来了）

        ★ 为什么要有 checked 版（2026-11-10 七号鱼）：
          原实现是 `except ValueError: continue`，认不出的段**静默丢掉**。
          于是 percent="1/3" → 列表为空 → 粉伤按 0 算，还照常返回 ok=True，
          群里就念出「百分比伤害 0」。**静默失败比报错危险得多。**

          本函数只负责「如实上报」，要不要报错由调用方决定。

          percent_mode=True 时额外吃「1/3」「三分之一」「33%」这类写法
          （走 parse_ratio）。flat 这类「点数」通道不要开，否则 "1/2"
          会被当成 0.5 点而不是报错。
        """
        s = str(raw if raw is not None else "").strip().replace("，", ",")
        if not s:
            return [], []
        vals: list[float] = []
        bad: list[str] = []
        for part in s.split(","):
            part = part.strip()
            if not part:
                continue
            try:
                vals.append(float(part))
                continue
            except ValueError:
                pass
            if percent_mode:
                rv = CombatMixin.parse_ratio(part)
                if rv is not None:
                    vals.append(rv)
                    continue
            bad.append(part)
        return vals, bad


    @staticmethod
    def _parse_segments(raw: str, *, percent_mode: bool = False) -> list[float]:
        """旧签名兼容层：只要数值，丢弃错误信息。

        新代码请用 `_parse_segments_checked`。这个包装留着是防止
        还有只想要列表、不在乎坏段的地方。
        """
        vals, _ = CombatMixin._parse_segments_checked(raw, percent_mode=percent_mode)
        return vals


    @staticmethod
    def _norm_pct(v: float) -> float:
        """宽容处理「20」「0.2」「20%」三种写法 → 都变 0.2。"""
        try:
            x = float(v)
        except (TypeError, ValueError):
            return 0.0
        if abs(x) > 1.0:
            return x / 100.0
        return x


    def _resolve_random(self, random: Any) -> tuple[float | None, str]:
        """把 random 参数解析成 (random_factor or None, 说明文字)。

        None 表示「要区间」（交给 combo_damage 用 217/255~255/255 算两端）。
        """
        if isinstance(random, (int, float)) and not isinstance(random, bool):
            n = int(random)
            if self.DMG_FLOAT_MIN <= n <= self.DMG_FLOAT_MAX:
                return n / 255.0, f"浮动取第 {n} 档（{n}/255）"
            # 兼容 0~1 的小数写法
            if 0.0 < float(random) <= 1.0:
                return float(random), f"浮动 ×{float(random):.4f}（非整数档，注意 39 档口径）"
            return None, "浮动参数超出范围，按区间算"

        key = str(random or "").strip().lower()
        # ★ 数字字符串（CLI 传进来的 "236"）要能识别成档位
        if key.isdigit():
            n = int(key)
            if self.DMG_FLOAT_MIN <= n <= self.DMG_FLOAT_MAX:
                return n / 255.0, f"浮动取第 {n} 档（{n}/255）"
            return None, f"浮动档位 {n} 超出 217~255，按区间算"
        if key in ("", "range", "all", "区间"):
            return None, "浮动按 217~255 全区间（39 档）"
        if key == "min":
            return self.DMG_FLOAT_MIN / 255.0, "浮动取下限 217/255"
        if key == "max":
            return self.DMG_FLOAT_MAX / 255.0, "浮动取上限 255/255（1/39 概率）"
        if key in ("avg", "mid", "average"):
            mid = (self.DMG_FLOAT_MIN + self.DMG_FLOAT_MAX) // 2
            return mid / 255.0, f"浮动取中位第 {mid} 档（{mid}/255）"
        return None, f"浮动参数「{random}」没认出来，按区间算"


    def _resolve_resist(self, resist: Any) -> tuple[float, float, float, list[str]]:
        """抗性档位 → (暴击抗, 固伤抗, 百分比抗, 认不出的片段)。

        ★ 2026-11-10：原来认不出的写法会 fallback 成满抗 0.35 ——
          也就是传 resist="abc" 被静默当成「满抗性」算。现在把坏片段带出去，
          由 dmg_view 统一报错。
        """
        if isinstance(resist, (int, float)) and not isinstance(resist, bool):
            v = self._norm_pct(float(resist))
            return v, v, v, []
        key = str(resist or "").strip().lower()
        if key in ("", "full", "满", "满抗"):
            return 0.35, 0.35, 0.35, []
        if key in ("none", "no", "无", "零"):
            return 0.0, 0.0, 0.0, []
        parts, bad = self._parse_segments_checked(str(resist), percent_mode=True)
        if bad:
            # 有认不出的就先不猜，把坏片段交给调用方报错
            return 0.35, 0.35, 0.35, bad
        if len(parts) >= 3:
            return (self._norm_pct(parts[0]), self._norm_pct(parts[1]),
                    self._norm_pct(parts[2]), [])
        if len(parts) == 1:
            v = self._norm_pct(parts[0])
            return v, v, v, []
        return 0.35, 0.35, 0.35, []


    def dmg_view(
        self,
        *,
        power: int,
        atk: int,
        defense: int,
        level: int = 100,
        attack_type: str = "",
        defend_type: str = "",
        type_mult: float = 0.0,
        type_mult_cap: float = 0.0,
        stab: float = 1.0,
        crit: float = 1.0,
        other: float = 1.0,
        random: Any = "range",
        power_boost: float = 0.0,
        power_flat: float = 0.0,
        variable_power: bool = False,
        general_add: float = 0.0,
        extra_add: str = "",
        general_reduce: float = 0.0,
        extra_reduce: str = "",
        resist: Any = "full",
        flat: str = "",
        percent: str = "",
        true_damage: float = 0.0,
        attr_damage: float = 0.0,
        attr_type: str = "",
        atk_stage: int = 0,
        defense_stage: int = 0,
        hits: int = 1,
        target_hp: float = 0.0,
    ) -> dict[str, Any]:
        """伤害计算的语义层。返回结构化结果，不做排版。

        判定字段（两边都必须渲染）：
          float_hint   —— 浮动口径说明（39 档，不是连续区间）
          slot_hints   —— 各增伤/减伤来源被归到哪个乘区的说明
          empty_hint   —— 参数不合法时的提示
        """
        import math as _m
        try:
            # ★ 2026-12-15：本文件从 db.py（插件根）搬进 kb_core/ 后，`.` 变成了 kb_core，
            #   `from . import formula` 会去找 kb_core.formula（不存在）→ 掉到下面
            #   `import formula` 也找不到（绝对导入要插件根在 sys.path）→
            #   `seer_damage` 报 `No module named 'formula'`（bot 12-15 01:57 验出来的）。
            from .. import formula as _f
        except Exception:
            import formula as _f  # type: ignore

        view: dict = {
            "ok": False,
            "empty_hint": None,
            "float_hint": None,
            "slot_hints": [],
            "result": None,
            "inputs": {},
        }

        if power is None or atk is None or defense is None:
            view["empty_hint"] = "参数不全：power / atk / defense 三个必须给。"
            return view
        if defense <= 0:
            view["empty_hint"] = "defense 必须大于 0。"
            return view
        # 2026-11-04（四号鱼）：负威力和 0 连击原来会静默算出结果 ——
        # power=-50 被 max(1.0, ...) 夹成 1 威力，最后报「2 点伤害」；
        # hits=-3 被当成 1 段，报的还是正常数值。群里问「这招打多少」时这种数字最误导。
        if float(power) < 0:
            view["empty_hint"] = f"power 不能为负（收到 {power}）。威力最低按 0 算。"
            return view
        if int(hits or 1) < 1:
            view["empty_hint"] = f"hits 至少为 1（收到 {hits}）。"
            return view

        # ① 威力加成（改威力，不改总伤）
        # ★ 变威力技能不吃任何威力层加成（2026-11-04）
        #   依据 facts「变威力·暴击为何无视双防强化」里的覆盖清单：
        #     烧伤面板威力减半、**威力宝石**、…、**特性单属性增伤**
        #   所以这一类技能要把 power_boost 和 power_flat 一起清零，
        #   不能只关其中一个。
        _pb = float(power_boost or 0.0)
        _pf = float(power_flat or 0.0)
        if variable_power and (_pb or _pf):
            view["slot_hints"].append(
                "变威力技能：威力层加成一律不生效"
                f"（已忽略 特性单属性加成 {_pb:+.0%}、威力宝石 +{_pf:.0f}）"
            )
            _pb = 0.0
            _pf = 0.0
        # 百分比先乘，固定值后加 —— 威力宝石原文「不受其他威力提升/下降效果加成」
        pw_pct = float(power) * (1.0 + self._norm_pct(_pb))
        pw = max(1.0, pw_pct + _pf)
        if _pb:
            view["slot_hints"].append(
                f"威力加成 {_pb:+.0%} → 威力 {power}→{pw_pct:.0f}（改的是威力，不是总伤）"
            )
        if _pf:
            view["slot_hints"].append(
                f"威力宝石 +{_pf:.0f} 点 → 威力合计 {pw:.0f}"
                "（固定值，不吃其他威力加成/下降）"
            )

        # ② 浮动
        rf, float_desc = self._resolve_random(random)
        view["float_hint"] = (
            float_desc + "；(217~255)/255 共 39 个离散档，每档 1/39≈2.56%，"
            "不是 [0.85,1.0] 连续区间"
        )

        # ③ 增伤/减伤解析
        extra_add_list, extra_add_bad = self._parse_segments_checked(extra_add, percent_mode=True)
        extra_red_list, extra_red_bad = self._parse_segments_checked(extra_reduce, percent_mode=True)
        gen_add = self._norm_pct(general_add)
        gen_red = self._norm_pct(general_reduce)

        # 额外乘区连乘
        extra_add_factor = 1.0
        for x in extra_add_list:
            extra_add_factor *= (1.0 + self._norm_pct(x))
        extra_red_kept = 1.0
        for x in extra_red_list:
            extra_red_kept *= (1.0 - self._norm_pct(x))

        if extra_add_list:
            view["slot_hints"].append(
                "额外增伤（连乘）：" + " × ".join(f"{self._norm_pct(x):.0%}" for x in extra_add_list)
                + f" → ×{extra_add_factor:.4f}"
            )
        if gen_add:
            view["slot_hints"].append(f"通用增伤（相加）：+{gen_add:.0%} → ×{1+gen_add:.4f}")
        if extra_red_list:
            view["slot_hints"].append(
                "额外减伤（连乘）：" + " × ".join(f"{self._norm_pct(x):.0%}" for x in extra_red_list)
                + f" → 保留 {extra_red_kept:.4f}"
            )
        if gen_red:
            view["slot_hints"].append(f"通用减伤（相加）：-{gen_red:.0%} → 保留 {1-gen_red:.4f}")

        # 总增伤/减伤（通用相加，额外已连乘进因子）
        total_add = (1.0 + gen_add) * extra_add_factor
        # ★ total_red 是「减伤比例」不是「保留比例」：
        #   总减伤 = 1 - (1-通用) × Π(1-额外)
        #   之前写成 (1-gen_red)*extra_red_kept，无减伤时得 1.0，导致 ×(1-1)=0 全打光
        total_red = 1.0 - (1.0 - gen_red) * extra_red_kept

        # ④ 等级换算
        stage_mult = getattr(_f, "stage_mult", None)
        atk_real = float(atk)
        def_real = float(defense)
        if stage_mult:
            if atk_stage:
                atk_real = atk * stage_mult(int(atk_stage))
                view["slot_hints"].append(f"攻击等级 {atk_stage:+d} → 面板 {atk}→{atk_real:.0f}")
            if defense_stage:
                def_real = defense * stage_mult(int(defense_stage))
                view["slot_hints"].append(f"防御等级 {defense_stage:+d} → 面板 {defense}→{def_real:.0f}")

        # ④.5 克制倍率：显式给了 type_mult 就用它，否则用攻击/防守属性算
        tm = float(type_mult or 0.0)
        if tm <= 0:
            if attack_type and defend_type:
                try:
                    tv = self.type_view(attack_type, defend_type)
                    tm = float(tv.get("mult") or 1.0)
                    view["slot_hints"].append(
                        f"克制 {attack_type}→{defend_type} = ×{tm}"
                        + (f"（{tv.get('rule_hint')}）" if tv.get("rule_hint") else "")
                    )
                    if tv.get("missing_hint"):
                        view["slot_hints"].append(tv["missing_hint"])
                except Exception:
                    tm = 1.0
            else:
                tm = 1.0
        else:
            view["slot_hints"].append(f"克制倍率（显式给定）= ×{tm}")

        # ④.6 属性伤害的克制倍率（attr_mult）
        attr_mult = 1.0
        _at = str(attr_type or attack_type or "").strip()
        if attr_damage and _at and defend_type:
            try:
                attr_mult = float(self.type_view(_at, defend_type).get("mult") or 1.0)
                view["slot_hints"].append(f"属性伤害克制 {_at}→{defend_type} = ×{attr_mult}")
            except Exception:
                attr_mult = 1.0

        # ⑤ 抗性三件套
        cr, fr, pr, resist_bad = self._resolve_resist(resist)

        # ⑥ 分类型伤害解析
        flat_list, flat_bad = self._parse_segments_checked(flat)
        pct_list, pct_bad = self._parse_segments_checked(percent, percent_mode=True)

        # ★ 2026-11-10：百分比通道的系数是「目标最大体力的倍数」。
        #
        #   阈值这里踩过一次坑：最初写「正常上限 1.0（100% 体力）」，是错的。
        #   一层的「固定伤害、百分比伤害提升 N%」就能把它顶上去，实例如下：
        #
        #     帝录天锋 #4903 魂印#2090 + 敕赦千铭（先制+3）+ 追命宝石Ⅴ
        #       魂印：体力<1/2 时「攻击伤害为 0 时吸取对手 100% 体力」
        #       敕赦千铭：2回合内自身造成的固伤、百分比伤害 +30%
        #       追命Ⅴ：攻击伤害为 0 时吸取对手最大体力 20%
        #       → 单段 130% / 26%，逐段过 35% 抗后合计 101.4%（H=1165 时 101.5%）
        #       → 两层增粉（魂印登场效果那条也叠）则到 124.8%
        #
        #   所以这里不设「理论上限」，只设一个「明显是写法错误」的门槛：
        #   5.0 倍体力。真实的极端套路到不了这个量级，但想写 33% 却传了 "33"
        #   会被拦住（原来会算出 floor(1165×33)=38445 这种离谱值）。
        _pct_over = [x for x in pct_list if abs(x) > 5.0]
        if _pct_over:
            pct_bad = list(pct_bad) + [
                f"{x:g}（超过 5 倍体力，是不是想写 {x * 100:g}% 或 {x / 100:g}）"
                for x in _pct_over
            ]
            pct_list = [x for x in pct_list if abs(x) <= 5.0]

        # ★ 认不出的写法一律停下来报错，不再静默当 0 —— 参数写法由调用方负责，
        #   但「没听懂」这件事必须说出来，否则群里会念出「粉伤 0」这种假结论。
        _seg_bad: list[str] = []
        for _label, _bad_parts, _hint in (
            ("extra_add", extra_add_bad, "额外增伤写小数，如 0.2 或 0.2,0.15"),
            ("extra_reduce", extra_red_bad, "额外减伤写小数，如 0.1"),
            ("flat", flat_bad, "固定伤害写点数，如 5 或 1,1,1"),
            ("percent", pct_bad, "百分比写系数，如 0.125 / 1/3 / 33%"),
            ("resist", resist_bad, "抗性写 full / none / 0.35，或 0.35,0.2,0.1"),
        ):
            if _bad_parts:
                _seg_bad.append(f"{_label}：「{'、'.join(_bad_parts)}」认不出（{_hint}）")
        if _seg_bad:
            view["empty_hint"] = (
                "参数里有认不出的写法，已停下不猜 —— " + "；".join(_seg_bad)
            )
            return view

        # ⑦ 算
        try:
            _h = max(1, int(hits or 1))
            if _h > 1:
                # ── 连击专用链（facts「冰王·强一先手」确认的顺序）──
                #   base → 本系/克制 → floor → 浮动 → floor → 连击 → 增伤 → 减伤
                #   所以 combo_damage 这里只算到「× 连击」，增伤传 0，外面再乘。
                cr_ = _f.combo_damage(
                    int(level), int(round(pw)), int(round(atk_real)), int(round(def_real)),
                    stab=float(stab), type_mult=tm, crit=float(crit),
                    crit_reduce_pct=cr,
                    general_add=0.0,
                    extra_add_pct=0.0,
                    hit_count=_h,
                    reduce_total=0.0,
                    random_factor=rf,
                )
                _single_lo = int(cr_.get("single_min") or 0)
                _single_hi = int(cr_.get("single_max") or 0)
                _hit_lo = int(cr_.get("total_min") or 0)
                _hit_hi = int(cr_.get("total_max") or 0)
                # ② 乘增伤（通用相加 × 额外连乘）
                _add_lo = _m.floor(_hit_lo * total_add)
                _add_hi = _m.floor(_hit_hi * total_add)
                # ③ 乘减伤
                _fin_lo = _m.floor(_add_lo * (1.0 - min(total_red, 1.0)))
                _fin_hi = _m.floor(_add_hi * (1.0 - min(total_red, 1.0)))

                r = {
                    "attack_channel": _fin_lo,
                    "attack_channel_max": _fin_hi,
                    "single_channel": _single_lo,
                    "single_channel_max": _single_hi,
                    "hit_count": _h,
                    "before_add_min": _hit_lo,
                    "before_add_max": _hit_hi,
                    "flat_channel": 0, "percent_channel": 0,
                    "true_channel": int(true_damage or 0),
                    "attr_channel": 0,
                    "total_reduce": round(total_red, 3),
                }
                # 分类型伤害另算（不随连击翻倍）
                _ex = _f.settle(
                    int(level), int(round(pw)), int(round(atk_real)), int(round(def_real)),
                    type_mult=tm, type_mult_cap=float(type_mult_cap or 0.0),
                    stab=float(stab), crit=float(crit),
                    random_factor=(rf if rf is not None else 1.0),
                    general_add_pct=gen_add,
                    extra_add_pct=(extra_add_list[0] if extra_add_list else 0.0),
                    extra_add_more=(extra_add_list[1:] if len(extra_add_list) > 1 else None),
                    general_reduce_pct=gen_red,
                    extra_reduce_pct=(extra_red_list[0] if extra_red_list else 0.0),
                    extra_reduce_more=(extra_red_list[1:] if len(extra_red_list) > 1 else None),
                    crit_reduce_pct=cr,
                    flat_damage=(flat_list[0] if len(flat_list) == 1 else 0.0),
                    flat_segments=(flat_list if len(flat_list) > 1 else None),
                    flat_reduce=fr,
                    percent_damage=(pct_list[0] if len(pct_list) == 1 else 0.0),
                    percent_segments=(pct_list if len(pct_list) > 1 else None),
                    percent_reduce=pr,
                    true_damage=0.0,
                    attr_damage=float(attr_damage or 0.0),
                    attr_mult=attr_mult,
                    other=float(other or 1.0),
                    target_hp=float(target_hp or 0.0),
                )
                r["flat_channel"] = _ex.get("flat_channel", 0)
                r["percent_channel"] = _ex.get("percent_channel", 0)
                r["attr_channel"] = _ex.get("attr_channel", 0)
                r["total"] = (_fin_lo + int(r["flat_channel"]) + int(r["percent_channel"])
                              + int(r["true_channel"]) + int(r["attr_channel"]))
                r["total_max_all"] = (_fin_hi + int(r["flat_channel"]) + int(r["percent_channel"])
                                      + int(r["true_channel"]) + int(r["attr_channel"]))
                view["slot_hints"].append(
                    f"连击 ×{_h}：单段 {_single_lo}~{_single_hi} → ×{_h} = {_hit_lo}~{_hit_hi}"
                    f"（增伤在连击之后乘）→ 增伤后 {_add_lo}~{_add_hi} → 减伤后 {_fin_lo}~{_fin_hi}"
                )
            else:
                # ── 单段：走 settle 的全通道 ──
                #
                # ★ 2026-11-08 修（bot 自测报的 bug）：
                #   range 模式原来写 `random_factor=(rf if rf is not None else 1.0)`，
                #   rf=None 被当成 1.0 = 255/255 满浮动 —— **区间丢了，只出上限**。
                #   bot 反馈「random 传 range 只给单值，要传 min、max 才区分得开」。
                #   现在 rf=None 时分别按 217/255 和 255/255 各算一次，
                #   把下限放进 *_min 字段，并给一个 float_range。
                def _settle_one(_rf_val):
                    return _f.settle(
                        int(level), int(round(pw)), int(round(atk_real)), int(round(def_real)),
                        type_mult=tm,
                        type_mult_cap=float(type_mult_cap or 0.0),
                        stab=float(stab),
                        crit=float(crit),
                        random_factor=_rf_val,
                        general_add_pct=gen_add,
                        extra_add_pct=(extra_add_list[0] if extra_add_list else 0.0),
                        extra_add_more=(extra_add_list[1:] if len(extra_add_list) > 1 else None),
                        general_reduce_pct=gen_red,
                        extra_reduce_pct=(extra_red_list[0] if extra_red_list else 0.0),
                        extra_reduce_more=(extra_red_list[1:] if len(extra_red_list) > 1 else None),
                        crit_reduce_pct=cr,
                        flat_damage=(flat_list[0] if len(flat_list) == 1 else 0.0),
                        flat_segments=(flat_list if len(flat_list) > 1 else None),
                        flat_reduce=fr,
                        percent_damage=(pct_list[0] if len(pct_list) == 1 else 0.0),
                        percent_segments=(pct_list if len(pct_list) > 1 else None),
                        percent_reduce=pr,
                        true_damage=float(true_damage or 0.0),
                        attr_damage=float(attr_damage or 0.0),
                        attr_mult=attr_mult,
                        other=float(other or 1.0),
                        target_hp=float(target_hp or 0.0),
                    )

                if rf is None:
                    _lo = _settle_one(self.DMG_FLOAT_MIN / 255.0)
                    _hi = _settle_one(1.0)
                    r = dict(_hi)
                    r["total_min"] = _lo.get("total")
                    r["attack_channel_min"] = _lo.get("attack_channel")
                    r["float_range"] = [_lo.get("total"), _hi.get("total")]
                    r["float_range_pct"] = [
                        round(self.DMG_FLOAT_MIN / 255.0, 4), 1.0]
                else:
                    r = _settle_one(rf)
        except Exception as exc:
            view["empty_hint"] = f"计算失败：{exc}"
            return view

        view["ok"] = True
        view["result"] = r
        view["inputs"] = {
            "level": level, "power": power, "power_real": pw, "atk": atk, "defense": defense,
            "atk_real": atk_real, "def_real": def_real,
            "stab": stab, "crit": crit, "other": other, "hits": hits,
            "general_add": gen_add, "extra_add_factor": extra_add_factor,
            "general_reduce": gen_red, "extra_reduce_keep": extra_red_kept,
            "total_add": total_add, "total_red": total_red, "type_mult": tm,
            "type_mult_cap": type_mult_cap,
            "resist": (cr, fr, pr),
            "flat": flat_list, "percent": pct_list,
            "true_damage": true_damage, "attr_damage": attr_damage, "attr_type": attr_type,
            "target_hp": target_hp,
        }
        return view


    TYPE_SEPS = ("/", "、", ",", "，", "+", "|", "·", " ")


    def parse_type_list(self, raw: str) -> list[str]:
        """把「火/草」「火、草」「次元龙」这类写法拆成属性列表。"""
        text = str(raw or "").strip()
        if not text:
            return []
        for sep in self.TYPE_SEPS:
            if sep in text:
                return [x.strip() for x in text.split(sep) if x.strip()][:2]
        if text in self._type_names():
            return [text]
        # 无分隔符的双属性写法（如「次元龙」）：按已知属性名切分
        names = sorted(self._type_names(), key=len, reverse=True)
        parts: list[str] = []
        rest = text
        while rest and len(parts) < 2:
            for n in names:
                if rest.startswith(n):
                    parts.append(n)
                    rest = rest[len(n):]
                    break
            else:
                break
        if parts and not rest:
            return parts
        return [text]


    def _type_names(self) -> set[str]:
        cached = getattr(self, "_type_name_cache", None)
        if cached is None:
            cached = {str(r[0]) for r in self._q("select name from element_type")}
            self._type_name_cache = cached
        return cached


    def _raw_mult(self, attack: str, defend: str) -> float | None:
        rows = self._q(
            """select r.multiple from elementtyperelationorm r
               join element_type a on a.id=r.source_id
               join element_type d on d.id=r.target_id
               where a.name=? and d.name=?""",
            (attack.strip(), defend.strip()),
        )
        return float(rows[0][0]) if rows else None


    # ────────────────────────────────────────────────────────────
    # 语义层：type_view —— 属性克制的唯一判定源
    #
    # 原来 bot 的 seer_type_chart 和 CLI 的 cmd_type 各写一份拆解/合成规则说明，
    # 而且 bot 那份走配置 dual_type_mode（曾经可能是 multiply），
    # 两边口径可以不一致。现在倍率、拆解、合成规则、缺失警告都只在这里产。
    # ────────────────────────────────────────────────────────────
    def type_view(self, attack: str, defend: str, mode: str = "seer") -> dict[str, Any]:
        """属性克制的语义层：只产结构化数据，不做排版。

        返回里 rule_hint / missing_hint 是**必须被两边呈现**的判定字段。
        """
        atk = self.parse_type_list(attack)
        dfd = self.parse_type_list(defend)
        if not atk or not dfd:
            return {
                "error": "属性名解析失败",
                "available": self.type_names(),
                "atk": atk, "dfd": dfd, "mult": None,
                "feel": None, "pairs": [], "rule_hint": None, "missing_hint": None,
            }

        d = self.type_multiplier_detail(atk, dfd, mode=mode)
        mult = d.get("mult")

        view: dict = {
            "error": d.get("error"),
            "atk": atk,
            "dfd": dfd,
            "mult": mult,
            "feel": None,
            "pairs": d.get("pairs") or [],
            "contribs": d.get("contribs") or [],
            "rule_hint": None,
            "missing_hint": None,
        }

        if mult is not None:
            if mult == 0:
                view["feel"] = "完全免疫"
            elif mult > 1:
                view["feel"] = "克制"
            elif mult < 1:
                view["feel"] = "被抵抗"
            else:
                view["feel"] = "无克制关系"

        # 缺失关系警告
        if d.get("missing"):
            view["missing_hint"] = (
                "⚠ 库中缺少这些关系：" + "、".join(d["missing"])
                + "（已按 ×1.0 占位，不能当成确定结论。"
                "先说「库里没有收录这条关系」，再按属性常识给推断值并标明是推断，"
                "不要把占位的 ×1.0 说成真实倍率）"
            )

        # 合成规则说明（判定字段·两边必须渲染）
        pairs = view["pairs"]
        if len(pairs) > 1 and mult is not None:
            vals = [m for _, _, m in pairs]
            if len(dfd) == 1:
                if len(vals) == 2:
                    if vals[0] == 2 and vals[1] == 2:
                        view["rule_hint"] = (
                            "双2特例：两项都是 ×2 → 相加得 ×4（不除以2）。"
                            "★ 双系防守里每一侧内部也要走这条，别把 2.0+2.0 平均成 2.0"
                        )
                    elif 0 in vals:
                        view["rule_hint"] = f"含免疫(×0)：两项相加后 ÷4 = ×{mult}"
                    else:
                        view["rule_hint"] = (
                            f"其他情形：两项相加后 ÷2 = ×{mult}"
                        )
            else:
                # 双系防守：每侧内部先按三联规则算，再对两侧取平均
                sides = []
                for side in dfd:
                    sv = [m for _, y, m in pairs if y == side]
                    if len(sv) == 2:
                        a, b = sv
                        if a == 2 and b == 2:
                            sides.append((side, 4.0, "×2+×2=×4"))
                        elif 0 in sv:
                            sides.append((side, (a + b) / 4, f"(×{a}+×{b})÷4"))
                        else:
                            sides.append((side, (a + b) / 2, f"(×{a}+×{b})÷2"))
                    elif len(sv) == 1:
                        sides.append((side, sv[0], f"×{sv[0]}"))
                detail = "；".join(f"{s} 侧 {r} = ×{v}" for s, v, r in sides)
                view["rule_hint"] = (
                    "双系防守：每侧的两位攻方先按三联规则算出该侧系数，再对各侧取平均"
                    + ("（" + detail + "）" if detail else "")
                    + f" → ×{mult}"
                )
        elif len(pairs) == 1 and mult is not None:
            view["rule_hint"] = f"单系对单系：直接取表值 ×{mult}"

        return view


    def type_multiplier_detail(
        self,
        attack_types: list[str],
        defend_types: list[str],
        mode: str = "seer",
        cap: float = 0.0,
    ) -> dict[str, Any]:
        """双属性克制。

        ★ 默认 mode 必须是 "seer"（2026-11-03 改）：
          "multiply" 是简单相乘，会把双→双算成 0.5×0.5=0.25 之类的错值；
          赛尔官方用的是见「双2特例 / 含0除4 / 其余平均」那一套。
          之前默认是 multiply，靠配置 dual_type_mode=seer 兜着，
          但只要有人不传 mode 就会静默退回错误算法 —— 这种默认值是陷阱。
        """
        atk = [t for t in attack_types if t][:2]
        dfd = [t for t in defend_types if t][:2]
        # 攻击侧也允许 2 个：赛尔存在双属性技能（例：阅世 = 次元·龙）

        pairs: list[tuple[str, str, float]] = []
        missing: list[str] = []
        for a in atk:
            for d in dfd:
                m = self._raw_mult(a, d)
                if m is None:
                    # 库里没有这条关系：不要默认 1.0，标记出来让上层显式说明
                    missing.append(f"{a}→{d}")
                    m = 1.0
                pairs.append((a, d, m))
        if not pairs:
            return {"mult": None, "pairs": [], "mode": mode, "missing": missing}
        values = [p[2] for p in pairs]
        if mode == "seer" and len(atk) >= 2 and len(dfd) >= 2:
            # 双属性技能 × 双属性防守：
            # 每个技能系各自按「单系 vs 双防守」结算，含 ×0（免疫）的系别直接记 0，
            # 再把两个系别的结果取平均。
            # 例：次元·龙 → 冰/暗影：次元含免疫→0；龙=(2+1)/2=1.5 → (0+1.5)/2 = ×0.75
            # 正确算法：**拆防守方**（不能拆攻击方），
            # 每个防守系算出「双→单」的系数（双2得4 / 含0除4 / 其他除2），
            # 最后对这些系数取平均。
            # 旧实现遍历攻击方、且含0时"整系记0"，会把
            #   战斗·龙 → 冰/暗影 算成 1.375（应为 2.375）
            contribs = []
            for d in dfd:
                vals = [m for _, y, m in pairs if y == d]
                if not vals:
                    continue
                if len(vals) == 1:
                    contribs.append(vals[0])
                elif len(vals) == 2:
                    v1, v2 = vals[0], vals[1]
                    if v1 == 2 and v2 == 2:
                        contribs.append(4.0)
                    elif 0 in vals:
                        contribs.append((v1 + v2) / 4)
                    else:
                        contribs.append((v1 + v2) / 2)
                else:
                    contribs.append(sum(vals) / len(vals))
            mult = sum(contribs) / len(contribs) if contribs else 1.0
            return {
                "mult": round(mult, 3),
                "raw": round(mult, 3),
                "pairs": pairs,
                "mode": "seer-dual-skill",
                "cap": cap,
                "missing": missing,
                "contribs": [round(c, 3) for c in contribs],
            }
        if mode == "seer":
            # 完全复刻「伤害计算器1.1」的 SX_KZ 规则
            n = len(values)
            if n == 1:
                mult = values[0]
            elif n == 2:
                if values[0] == 2 and values[1] == 2:
                    mult = 4.0
                elif 0 in values:
                    mult = sum(values) / 4
                else:
                    mult = sum(values) / 2
            else:
                mult = sum(values) / 4 + sum(0.5 for v in values if v == 2)
        elif mode == "max":
            mult = max(values)
        elif mode == "average":
            mult = sum(values) / len(values)
        else:
            mult = 1.0
            for v in values:
                mult *= v
        raw_mult = mult
        if cap and cap > 0:
            mult = min(mult, cap)
        return {
            "mult": round(mult, 3),
            "raw": round(raw_mult, 3),
            "pairs": pairs,
            "mode": mode,
            "cap": cap,
            "missing": missing,
            "incomplete": bool(missing),
        }


    def type_multiplier(self, attack_type: str, defend_type: str) -> float | None:
        """支持单属性或双属性（如「火/草」）。"""
        detail = self.type_multiplier_detail(
            self.parse_type_list(attack_type), self.parse_type_list(defend_type)
        )
        return detail["mult"]


    def type_names(self) -> list[str]:
        return [r[0] for r in self._q("select name from element_type order by id")]


