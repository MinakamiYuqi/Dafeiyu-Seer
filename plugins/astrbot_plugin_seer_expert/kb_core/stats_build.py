# -*- coding: utf-8 -*-
"""Stats, nature/EV tables, equipment bonuses, soulmod, and config/stat views."""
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


class StatsBuildMixin:
    # ────────────────────────────────────────────────────────────
    # 语义层：stat_view —— 面板计算的唯一来源
    #
    # 原来这套算式只写在 seer-cli/seer.py 里（stat_value / _nature_mult /
    # lookup_mintmark），bot 侧没有对应工具，导致「算完整面板」这类问题
    # 只能转给 DSH。2026-11-03 下沉到这里，两边共用。
    # ────────────────────────────────────────────────────────────
    _STAT_CN = {"atk": "攻击", "def": "防御", "sp_atk": "特攻",
                "sp_def": "特防", "spd": "速度", "hp": "体力"}


    # ★ 25 种性格完整表（2026-11-03 修正）
    #   旧版硬编码有 5 处错名 + 漏 4 个：
    #     淘气→顽皮 · 乐天→无虑 · 温和→慎重 · 慎重(重复)→温顺 · 爽朗→开朗
    #     漏：孤独 / 害羞 / 实干 / 浮躁
    #   后果：用「顽皮」算玄武时性格完全不生效（加防、减特攻都丢了）。
    #   现在以 seerapi 的 nature+nature_attr 为准，运行时按库动态构建，
    #   这里只留一份**离线兜底表**（与库同源，照 facts 抄）。
    _NATURE_TABLE = {
        # 攻 +10%
        "孤独": ("atk", "def"), "固执": ("atk", "sp_atk"),
        "调皮": ("atk", "sp_def"), "勇敢": ("atk", "spd"),
        # 防 +10%
        "大胆": ("def", "atk"), "顽皮": ("def", "sp_atk"),
        "无虑": ("def", "sp_def"), "悠闲": ("def", "spd"),
        # 特攻 +10%
        "保守": ("sp_atk", "atk"), "稳重": ("sp_atk", "def"),
        "马虎": ("sp_atk", "sp_def"), "冷静": ("sp_atk", "spd"),
        # 特防 +10%
        "沉着": ("sp_def", "atk"), "温顺": ("sp_def", "def"),
        "慎重": ("sp_def", "sp_atk"), "狂妄": ("sp_def", "spd"),
        # 速度 +10%
        "胆小": ("spd", "atk"), "急躁": ("spd", "def"),
        "开朗": ("spd", "sp_atk"), "天真": ("spd", "sp_def"),
        # 平衡
        "害羞": ("atk", "atk"), "实干": ("atk", "atk"),
        "坦率": ("atk", "atk"), "浮躁": ("atk", "atk"),
        "认真": ("atk", "atk"),
    }


    @classmethod
    def _nature_mult(cls, nature: str, key: str) -> float:
        """性格对该项的修正：+10% / -10% / 无。"""
        if not nature:
            return 1.0
        pair = cls._NATURE_TABLE.get(str(nature).strip())
        if not pair:
            return 1.0
        up, down = pair
        if up == down:
            return 1.0
        if key == up:
            return 1.1
        if key == down:
            return 0.9
        return 1.0


    @staticmethod
    def _stat_value(base: int, talent: int, ev: int,
                    nature_mult: float = 1.0, is_hp: bool = False) -> int:
        """满级（100）单项能力值。

        ★ 公式（2026-11-03 用户点破「4点学习力=1点能力」后定案）：
            五项 = int( (种族×2 + 学习力/4 + 个体 + 5) × 性格修正 )
            体力 = int( 种族×2 + 学习力/4 + 个体 + 110 )

        ★ 唯一关键：**学习力 ÷ 4 保留小数，不取整**
            被性格修正的项，这 0.25/0.5/0.75 会被 ×1.1 或 ×0.9 放大，
            所以边际收益不是严格 4:1；
            没被性格修正的项（体力、中性项），int() 把小数砍掉，
            自然退化成「每 4 点学习力 = 1 点能力」。

        ★ 验证（全部与「精灵配置计算器」截图逐项对上）
          | 精灵 | 学习力 | 裸值 ×性格 | int | +额外 | 实测 |
          |---|---|---|---|---|---|
          | 南霜 4511 攻148×1.1 | 252 | 434.50 | 434 | +55 | 489 |
          | 南霜 4511 攻148×1.1 | 254 | 435.05 | 435 | +55 | 490 |
          | 盖亚 4947 攻160×1.1 | 253 | 461.175 | 461 | +55 | 516 |
          | 盖亚 4947 攻160×1.1 | 255 | 461.725 | 461 | +55 | 516 |
          | 无极圣武 4800 攻125×1.1 | 254 | 384.45 | 384 | +340 | 724 |
          | 玄武 4995 防120×1.1 | 253 | 373.175 | 373 | +240 | 613 |
          | 玄武 4995 体125 | 5 | 392.25 | 392 | +565 | 957 |

          中性项对照（种族100、天赋31）：
            ev 5/6/7 → 237，ev 8/9 → 238，等价 floor(ev/4) —— 即「4 点 = 1 点」

        ★ 为什么 253 和 255 有时一样、252 和 254 有时差 1：
          浮点除法给出 63.25 / 63.75，乘 1.1 后分别是 461.175 / 461.725，
          int() 都落 461 → 一样；
          而 63.0 / 63.5 乘 1.1 是 434.50 / 435.05，int() 分别 434 / 435 → 差 1。
        """
        # 2026-11-04（四号鱼）：游戏规则是单项学习力 0~255、个体 0~31。
        # 原来只夹了下限（max(0, ...)），所以 ev=9999 能算出攻 3139、talent=-5 能算出比 0 还低的数值。
        # LLM 传参不校验，这层必须自己守住。
        ev = min(255, max(0, int(ev)))
        talent = min(31, max(0, int(talent)))
        evq = ev / 4.0
        if is_hp:
            return int(base * 2 + evq + talent + 110)
        raw = (base * 2 + evq + talent + 5) * nature_mult
        return int(raw)


    # ────────────────────────────────────────────────────────────
    # 语义层：build_view / mint_view —— 配装与刻印推荐的唯一来源
    #
    # 原来这两个只在 seer-cli 里（cmd_build / cmd_mint），bot 侧没有对应工具，
    # 导致「配装」这类问题只能转 DSH。2026-11-03 下沉到这里，两边共用。
    # ────────────────────────────────────────────────────────────
    PRESET_MINTS = {
        # ★ 规则：同系列可装 2 个 → 应该把「该维度最高 + 次要属性最好」的那款装两个，
        #   再搭一个别的系列。旧版三个都不同系列，白白浪费了每系列可装 2 个的额度。
        #   实例（爆盾特攻向）：刑天·破岳(防65/特防65/体100)×2 + 黄金残影·和谐(60/60/105)
        #     = 防190 特防190 体305；旧版各一个只有 防185 特防185 体305，少 10 点双防。
        "爆攻": {
            "physical": ["黄金残影·希望", "黄金残影·希望", "修罗·寂灭"],
            "special":  ["黄金残影·反抗", "黄金残影·反抗", "赤洲龙子·嘲风"],
        },
        "爆体": {
            # 体力 135 档：创造(攻49) 比 赑屃(攻47) 优 → 创造×2 + 赑屃
            "physical": ["黄金残影·创造", "黄金残影·创造", "赤洲龙子·赑屃"],
            # 自由(特攻49) 比 狻猊(特攻47) 优 → 自由×2 + 狻猊
            "special":  ["黄金残影·自由", "黄金残影·自由", "赤洲龙子·狻猊"],
        },
        # 爆盾 ＝ 双防拉满。刑天是双防最高档(65/65)，比赤洲龙子/黄金残影的 60/60 高
        "爆盾": {
            "physical": ["刑天·威临", "刑天·威临", "黄金残影·信仰"],
            "special":  ["刑天·破岳", "刑天·破岳", "黄金残影·和谐"],
        },
        "高速": {
            # 速度 45 档，睚眦/囚牛 次要属性更好
            "physical": ["赤洲龙子·囚牛", "赤洲龙子·囚牛", "炎龙·火舞"],
            "special":  ["赤洲龙子·睚眦", "赤洲龙子·睚眦", "炎龙·炽焰"],
        },
        "双刃": {
            "dual":     ["圣战之无限α", "圣战之无限α", "穹明拾光"],
            # ★ 2026-11-18：吃「六项之和」的魂印（无为觉者「所有能力值变为总和的一半」）
            #   按总和挑才是对的。实测全库总和最高两档：
            #     赤洲龙子·螭吻 310（攻55 防40 特攻55 特防40 速0 体120）
            #     帝皇·无极     310（攻50 防50 特攻50 特防50 速0 体110）
            #   同系列最多 2 个 → 螭吻×2 + 无极。
            #   原来给的双刃方案是 圣战之无限α(263)+穹明拾光(255)，总和差 55。
            "average":  ["赤洲龙子·螭吻", "赤洲龙子·螭吻", "帝皇·无极"],
        },
    }


    EV_BY_PRESET = {
        "爆攻": {
            "physical": {"atk": 252, "hp": 252, "spd": 4},
            "special":  {"sp_atk": 252, "hp": 252, "spd": 4},
        },
        "爆体": {
            "physical": {"hp": 252, "atk": 252, "spd": 4},
            "special":  {"hp": 252, "sp_atk": 252, "spd": 4},
        },
        # 爆盾 ＝ 双防拉满（通用均衡配装）
        "爆盾": {
            "physical": {"def": 252, "sp_def": 252, "hp": 4},
            "special":  {"def": 252, "sp_def": 252, "hp": 4},
        },
        "高速": {
            "physical": {"spd": 252, "atk": 252, "hp": 4},
            "special":  {"spd": 252, "sp_atk": 252, "hp": 4},
        },
        "双刃": {
            "*": {"atk": 252, "sp_atk": 252, "spd": 4},
        },
    }


    # ★ 群友说法 → 预设别名（2026-11-08 加）
    #   预设只有 5 个词，但群里说「爆速」「速攻」「极速」的非常多。
    #   不映射的后果（唐三那个 bug）：build_view 报「预设没有爆速」→
    #   bot 重试默认「爆攻」→ 先出一张爆攻配置图，再重试出高速的，连出两张。
    PRESET_ALIAS = {
        "爆速": "高速", "速攻": "高速", "极速": "高速", "高速流": "高速",
        "抢速": "高速", "速度": "高速", "满速": "高速",
        "攻击": "爆攻", "物攻": "爆攻", "特攻": "爆攻", "输出": "爆攻",
        "爆输出": "爆攻", "攻": "爆攻",
        "体力": "爆体", "血量": "爆体", "耐久": "爆体", "肉": "爆体", "满体": "爆体",
        "防御": "爆盾", "双防": "爆盾", "肉盾": "爆盾", "盾": "爆盾", "抗": "爆盾",
        "双攻": "双刃", "均衡": "双刃", "两开花": "双刃",
    }


    #: ★ 这些 preset = 「没指定方向」：空串 + 默认值「爆体」+ 它的别名。
    #   pet_build 里有专属配装时，它们**不该**把专属压掉（2026-11-25 鱼片：
    #   模型会主动填 preset="爆体"，结果有专属的精灵全出成通用爆体）。
    NO_DIRECTION_PRESETS = frozenset({"", "爆体", "体力", "血量", "耐久", "肉", "满体"})


    # ★ 每个预设的「主属性」——**只用来兜底**，真正该拿 254 的是
    #   「性格加成的那一项」（见 NATURE_UP）。
    #   教训（2026-11-08 用户点出）：预设名 ≠ 加成项。
    #   「爆体」预设的性格是固执(+攻)，体力根本不吃性格修正 ——
    #   实测 hp 252→572、hp 254→572（没变），而 atk 252→472、atk 254→473（+1）。
    #   所以爆体该把 254 给攻击，不是给体力。
    PRESET_MAIN = {
        "高速": ("spd",),
        "爆攻": ("atk", "sp_atk"),
        "爆体": ("hp",),
        "爆盾": ("def", "sp_def"),
        "双刃": ("atk", "sp_atk"),
    }


    # ★ 性格 → 被加成的属性（只有这一项吃 254 的小数收益）
    #   面板公式保留小数：254/4 = 63.5，乘 1.1 后比 63.0 多约 0.55 → 四舍五入 +1。
    #   没被性格加成的项：252/4 = 63 就已经是整数满级，254 纯浪费 2 点。
    NATURE_UP = {
        "固执": "atk", "开朗": "spd", "保守": "sp_atk", "胆小": "spd",
        "顽皮": "def", "大胆": "def", "慎重": "sp_def", "沉着": "sp_def",
        "坦率": "", "害羞": "", "认真": "", "浮躁": "",
    }


    # ★ 学习力极限表 —— 来源：鱼片 2026-11-01 提供的「获得 1.1 性格加成 学习力分配」表
    #
    # ★ 2026-11-08 内联（原来从 tools/ev_table.py 导入）：
    #   原代码曾用硬编码绝对路径 `sys.path.insert` + `import ev_table`，
    #   用的是**硬编码绝对路径**。工作区一挪、或插件在实例目录里独立跑，
    #   import 就失败 → 然后**静默退回 252**，正好是最初那个 bug 的成因。
    #   表只有 10 行，内联后插件自包含，这个坑从根上没了。
    #
    # 结构：种族末位 → (极限值, [(推荐投入, 剩余可分配), ...])
    #   极限值 = 该末位下某项的学习力有效上限（加成 70 档）
    #   推荐投入 = 保证「剩余学习力能被 4 整除」的 0 浪费值
    EV_LIMIT_TABLE = {
        0: (253, [(238, 272), (198, 312), (158, 352), (118, 392)]),
        5: (253, [(238, 272), (198, 312), (158, 352), (118, 392)]),
        1: (252, [(230, 280), (190, 320), (150, 360), (110, 400)]),
        6: (252, [(230, 280), (190, 320), (150, 360), (110, 400)]),
        2: (255, [(222, 288), (182, 328), (142, 368), (102, 408)]),
        7: (255, [(222, 288), (182, 328), (142, 368), (102, 408)]),
        3: (254, [(254, 256), (214, 296), (174, 336), (134, 376)]),
        8: (254, [(254, 256), (214, 296), (174, 336), (134, 376)]),
        4: (254, [(246, 264), (206, 304), (166, 344), (126, 384)]),
        9: (254, [(246, 264), (206, 304), (166, 344), (126, 384)]),
    }


    def ev_limit(self, base_stat: int) -> int:
        """按种族值末位查该项的学习力有效上限（极限值）；查不到返回 0。"""
        try:
            row = self.EV_LIMIT_TABLE.get(int(base_stat or 0) % 10)
        except Exception:
            return 0
        return int(row[0]) if row else 0


    # ★ 学习力「加成档」详细表 —— 来源：鱼片 2026-11-01 提供的第二张表（70 行 × 5 组）
    #
    # ★ 2026-11-08 内联（和 EV_LIMIT_TABLE 同样理由）：原来只在 tools/ev_table2.py，
    #   没有任何代码引用它 —— 等于「存着但用不上」，遇到「我要 +50 加成该投多少」
    #   这类问题只能重新推。表只有 70 行，内联成类属性，插件自包含。
    #
    # 结构：每条 = (加成档, {末位组: (所需学习力, 总和)}, 无性格加成时的学习力)
    #   组键 "1,6" 表示种族末位是 1 或 6；依此类推。
    #   「总和」= 该项 种族×2 + 天赋31 + 学习力/4 的整数值（表里给的参考口径）
    EV_BONUS_GROUPS = "1,6|2,7|3,8|4,9|5,0".split("|")


    EV_BONUS_ROWS = [
        (1, {"1,6": (1, 128), "2,7": (4, 127), "3,8": (3, 127), "4,9": (3, 127), "5,0": (2, 128)}, 4),
        (2, {"1,6": (5, 128), "2,7": (8, 127), "3,8": (7, 127), "4,9": (6, 128), "5,0": (6, 128)}, 8),
        (3, {"1,6": (8, 128), "2,7": (11, 127), "3,8": (11, 127), "4,9": (10, 128), "5,0": (9, 128)}, 12),
        (4, {"1,6": (12, 128), "2,7": (15, 127), "3,8": (14, 128), "4,9": (14, 128), "5,0": (13, 128)}, 16),
        (5, {"1,6": (16, 128), "2,7": (19, 127), "3,8": (18, 128), "4,9": (17, 128), "5,0": (16, 128)}, 20),
        (6, {"1,6": (19, 128), "2,7": (22, 128), "3,8": (22, 128), "4,9": (21, 128), "5,0": (20, 128)}, 24),
        (7, {"1,6": (23, 128), "2,7": (26, 128), "3,8": (25, 128), "4,9": (24, 128), "5,0": (24, 128)}, 28),
        (8, {"1,6": (27, 128), "2,7": (30, 128), "3,8": (29, 128), "4,9": (28, 128), "5,0": (27, 128)}, 32),
        (9, {"1,6": (30, 129), "2,7": (33, 128), "3,8": (32, 128), "4,9": (32, 128), "5,0": (31, 128)}, 36),
        (10, {"1,6": (34, 129), "2,7": (37, 128), "3,8": (36, 128), "4,9": (35, 128), "5,0": (35, 128)}, 40),
        (11, {"1,6": (38, 129), "2,7": (40, 128), "3,8": (40, 128), "4,9": (39, 128), "5,0": (38, 129)}, 44),
        (12, {"1,6": (41, 129), "2,7": (44, 128), "3,8": (43, 128), "4,9": (43, 128), "5,0": (42, 129)}, 48),
        (13, {"1,6": (45, 129), "2,7": (48, 128), "3,8": (47, 129), "4,9": (46, 129), "5,0": (46, 129)}, 52),
        (14, {"1,6": (48, 129), "2,7": (51, 128), "3,8": (51, 128), "4,9": (50, 129), "5,0": (49, 129)}, 56),
        (15, {"1,6": (52, 129), "2,7": (55, 128), "3,8": (54, 129), "4,9": (54, 129), "5,0": (53, 129)}, 60),
        (16, {"1,6": (56, 129), "2,7": (59, 128), "3,8": (58, 129), "4,9": (57, 129), "5,0": (56, 129)}, 64),
        (17, {"1,6": (59, 129), "2,7": (62, 129), "3,8": (62, 129), "4,9": (61, 129), "5,0": (60, 129)}, 68),
        (18, {"1,6": (63, 129), "2,7": (66, 129), "3,8": (65, 129), "4,9": (64, 129), "5,0": (64, 129)}, 72),
        (19, {"1,6": (67, 129), "2,7": (70, 129), "3,8": (69, 129), "4,9": (68, 129), "5,0": (67, 129)}, 76),
        (20, {"1,6": (70, 130), "2,7": (73, 129), "3,8": (72, 129), "4,9": (72, 129), "5,0": (71, 129)}, 80),
        (21, {"1,6": (74, 130), "2,7": (77, 129), "3,8": (76, 129), "4,9": (75, 129), "5,0": (75, 129)}, 84),
        (22, {"1,6": (78, 130), "2,7": (80, 129), "3,8": (80, 129), "4,9": (79, 129), "5,0": (78, 130)}, 88),
        (23, {"1,6": (81, 130), "2,7": (84, 129), "3,8": (83, 129), "4,9": (83, 129), "5,0": (82, 129)}, 92),
        (24, {"1,6": (85, 130), "2,7": (88, 129), "3,8": (87, 129), "4,9": (86, 130), "5,0": (86, 130)}, 96),
        (25, {"1,6": (88, 130), "2,7": (91, 129), "3,8": (91, 129), "4,9": (90, 130), "5,0": (89, 130)}, 100),
        (26, {"1,6": (92, 130), "2,7": (95, 129), "3,8": (94, 130), "4,9": (94, 130), "5,0": (93, 130)}, 104),
        (27, {"1,6": (96, 130), "2,7": (99, 129), "3,8": (98, 130), "4,9": (97, 130), "5,0": (96, 130)}, 108),
        (28, {"1,6": (99, 130), "2,7": (102, 130), "3,8": (102, 130), "4,9": (101, 130), "5,0": (100, 130)}, 112),
        (29, {"1,6": (103, 130), "2,7": (106, 130), "3,8": (105, 130), "4,9": (104, 130), "5,0": (104, 130)}, 116),
        (30, {"1,6": (107, 130), "2,7": (110, 130), "3,8": (109, 130), "4,9": (108, 130), "5,0": (107, 130)}, 120),
        (31, {"1,6": (110, 131), "2,7": (113, 130), "3,8": (112, 130), "4,9": (112, 130), "5,0": (111, 130)}, 124),
        (32, {"1,6": (114, 131), "2,7": (117, 130), "3,8": (116, 130), "4,9": (115, 130), "5,0": (115, 130)}, 128),
        (33, {"1,6": (118, 131), "2,7": (120, 130), "3,8": (120, 130), "4,9": (119, 130), "5,0": (118, 131)}, 132),
        (34, {"1,6": (121, 131), "2,7": (124, 130), "3,8": (123, 130), "4,9": (123, 130), "5,0": (122, 130)}, 136),
        (35, {"1,6": (125, 131), "2,7": (128, 130), "3,8": (127, 130), "4,9": (126, 131), "5,0": (126, 131)}, 140),
        (36, {"1,6": (128, 131), "2,7": (131, 130), "3,8": (131, 130), "4,9": (130, 131), "5,0": (129, 131)}, 144),
        (37, {"1,6": (132, 131), "2,7": (135, 130), "3,8": (134, 131), "4,9": (134, 131), "5,0": (133, 131)}, 148),
        (38, {"1,6": (136, 131), "2,7": (139, 130), "3,8": (138, 131), "4,9": (137, 131), "5,0": (136, 131)}, 152),
        (39, {"1,6": (139, 131), "2,7": (142, 131), "3,8": (142, 131), "4,9": (141, 131), "5,0": (140, 131)}, 156),
        (40, {"1,6": (143, 131), "2,7": (146, 131), "3,8": (145, 131), "4,9": (144, 131), "5,0": (144, 131)}, 160),
        (41, {"1,6": (147, 131), "2,7": (150, 131), "3,8": (149, 131), "4,9": (148, 131), "5,0": (147, 131)}, 164),
        (42, {"1,6": (150, 132), "2,7": (153, 131), "3,8": (152, 131), "4,9": (152, 131), "5,0": (151, 131)}, 168),
        (43, {"1,6": (154, 132), "2,7": (157, 131), "3,8": (156, 131), "4,9": (155, 131), "5,0": (155, 131)}, 172),
        (44, {"1,6": (158, 132), "2,7": (160, 131), "3,8": (160, 131), "4,9": (159, 131), "5,0": (158, 132)}, 176),
        (45, {"1,6": (161, 132), "2,7": (164, 131), "3,8": (163, 131), "4,9": (163, 131), "5,0": (162, 132)}, 180),
        (46, {"1,6": (165, 132), "2,7": (168, 131), "3,8": (167, 131), "4,9": (166, 132), "5,0": (166, 132)}, 184),
        (47, {"1,6": (168, 132), "2,7": (171, 131), "3,8": (171, 131), "4,9": (170, 132), "5,0": (169, 132)}, 188),
        (48, {"1,6": (172, 132), "2,7": (175, 131), "3,8": (174, 132), "4,9": (174, 132), "5,0": (173, 132)}, 192),
        (49, {"1,6": (176, 132), "2,7": (179, 131), "3,8": (178, 132), "4,9": (177, 132), "5,0": (176, 132)}, 196),
        (50, {"1,6": (179, 132), "2,7": (182, 132), "3,8": (182, 132), "4,9": (181, 132), "5,0": (180, 132)}, 200),
        (51, {"1,6": (183, 132), "2,7": (186, 132), "3,8": (185, 132), "4,9": (184, 132), "5,0": (184, 132)}, 204),
        (52, {"1,6": (187, 132), "2,7": (190, 132), "3,8": (189, 132), "4,9": (188, 132), "5,0": (187, 132)}, 208),
        (53, {"1,6": (190, 133), "2,7": (193, 132), "3,8": (192, 132), "4,9": (192, 132), "5,0": (191, 132)}, 212),
        (54, {"1,6": (194, 133), "2,7": (197, 132), "3,8": (196, 132), "4,9": (195, 132), "5,0": (195, 132)}, 216),
        (55, {"1,6": (198, 133), "2,7": (200, 132), "3,8": (200, 132), "4,9": (199, 132), "5,0": (198, 133)}, 220),
        (56, {"1,6": (201, 133), "2,7": (204, 132), "3,8": (203, 132), "4,9": (203, 132), "5,0": (202, 133)}, 224),
        (57, {"1,6": (205, 133), "2,7": (208, 132), "3,8": (207, 132), "4,9": (206, 133), "5,0": (206, 133)}, 228),
        (58, {"1,6": (208, 133), "2,7": (211, 132), "3,8": (211, 132), "4,9": (210, 133), "5,0": (209, 133)}, 232),
        (59, {"1,6": (212, 133), "2,7": (215, 132), "3,8": (214, 133), "4,9": (214, 133), "5,0": (213, 133)}, 236),
        (60, {"1,6": (216, 133), "2,7": (219, 132), "3,8": (218, 133), "4,9": (217, 133), "5,0": (216, 133)}, 240),
        (61, {"1,6": (219, 133), "2,7": (222, 133), "3,8": (222, 133), "4,9": (221, 133), "5,0": (220, 133)}, 244),
        (62, {"1,6": (223, 133), "2,7": (226, 133), "3,8": (225, 133), "4,9": (224, 133), "5,0": (224, 133)}, 248),
        (63, {"1,6": (227, 133), "2,7": (230, 133), "3,8": (229, 133), "4,9": (228, 133), "5,0": (227, 133)}, 252),
        (64, {"1,6": (230, 134), "2,7": (233, 133), "3,8": (232, 133), "4,9": (232, 133), "5,0": (231, 133)}, 256),
        (65, {"1,6": (234, 134), "2,7": (237, 133), "3,8": (236, 133), "4,9": (235, 133), "5,0": (235, 133)}, 260),
        (66, {"1,6": (238, 134), "2,7": (240, 133), "3,8": (240, 133), "4,9": (239, 133), "5,0": (238, 134)}, 264),
        (67, {"1,6": (241, 134), "2,7": (244, 133), "3,8": (243, 133), "4,9": (243, 133), "5,0": (242, 134)}, 268),
        (68, {"1,6": (245, 134), "2,7": (248, 133), "3,8": (247, 133), "4,9": (246, 134), "5,0": (246, 134)}, 272),
        (69, {"1,6": (248, 134), "2,7": (251, 133), "3,8": (251, 133), "4,9": (250, 134), "5,0": (249, 134)}, 276),
        (70, {"1,6": (252, 134), "2,7": (255, 133), "3,8": (254, 134), "4,9": (254, 134), "5,0": (253, 134)}, 280),
    ]


    def _ev_group_key(self, base_stat: int) -> str:
        """种族值末位 → 组键（"1,6" 这种）"""
        d = int(base_stat or 0) % 10
        inv = {1: "1,6", 6: "1,6", 2: "2,7", 7: "2,7", 3: "3,8",
               8: "3,8", 4: "4,9", 9: "4,9", 5: "5,0", 0: "5,0"}
        return inv.get(d, "")


    def ev_for_bonus(self, base_stat: int, bonus: int) -> tuple[int, int] | None:
        """「我要 +N 档加成」→ 需要投多少学习力。返回 (学习力, 总和) 或 None。"""
        key = self._ev_group_key(base_stat)
        if not key:
            return None
        for b, row, _plain in self.EV_BONUS_ROWS:
            if b == int(bonus):
                return row.get(key)
        return None


    def ev_bonus_of(self, base_stat: int, ev: int) -> int | None:
        """「我投了 N 点」→ 对应最高哪一档加成。"""
        key = self._ev_group_key(base_stat)
        if not key:
            return None
        best = None
        for b, row, _plain in self.EV_BONUS_ROWS:
            if row[key][0] <= int(ev or 0):
                best = b
        return best


    def ev_max_bonus(self, base_stat: int) -> tuple[int, int, int] | None:
        """单项 255 上限内最多吃到哪档加成。返回 (加成, 学习力, 总和)。"""
        key = self._ev_group_key(base_stat)
        if not key:
            return None
        best = None
        for b, row, _plain in self.EV_BONUS_ROWS:
            ev_needed, tot = row[key]
            if ev_needed <= 255:
                best = (b, ev_needed, tot)
        return best


    EV_MAX_AGAINST = {
        "phys": {"def": 252, "hp": 252, "spd": 4},      # 极限抗物理
        "spec": {"sp_def": 252, "hp": 252, "spd": 4},   # 极限抗特殊
    }


    NATURE_BY_STYLE = {
        # 物攻向：爆攻/爆体用固执；高速开朗；爆盾用顽皮(+防-特攻)、特盾用慎重(+特防-特攻)
        "physical": {"爆攻": "固执", "爆体": "固执", "高速": "开朗", "爆盾": "顽皮"},
        # 特攻向：爆攻/爆体用保守；高速胆小；爆盾用大胆(+防-攻)、特盾用沉着(+特防-攻)
        #   ★ 爆盾/特盾要「加防御、减掉没用的那一攻」，不能用保守（保守对防御零贡献）
        "special":  {"爆攻": "保守", "爆体": "保守", "高速": "胆小", "爆盾": "大胆"},
        # 双攻向：不动任何一项攻击，用平衡性格
        "dual":     {"爆攻": "坦率", "爆体": "坦率", "高速": "坦率", "爆盾": "坦率"},
    }


    _VS_CN = {"phys": "物理", "spec": "特殊"}


    def _default_nature(self, petname: str) -> str:
        """没指定性格时，按流派给一个**游戏里真实存在**的性格。

        ★ 2026-11-16 鱼片指出：这里原来填的是「中性」，而游戏 25 种性格
          （seerapi.nature id 0~24）里根本没有这一种 ——
          20~24 是「平衡发展」（害羞/实干/坦率/浮躁/认真），
          并没有「什么都不加」的性格。所以不能留空，也不能自己造一个。

        规则与 build_view 的 NATURE_BY_STYLE 一致：
          物攻向 固执(+攻−特攻) / 特攻向 保守(+特攻−攻) / 双攻向 坦率(平衡)
        """
        try:
            style = self.pick_style_by_stats(petname)
        except Exception:  # noqa: BLE001
            style = ""
        return (self.NATURE_BY_STYLE.get(style) or {}).get("爆攻", "坦率")


    def _resolve_ev_spec(
        self,
        petname: str,
        spec: str,
        *,
        nature: str = "",
        talent: int = 31,
        mints: list[str] | None = None,
        suit: str = "",
        title: str = "",
        eye: str = "",
        team_skip: str = "",
        budget: int = 510,
        hpup: int = 20,
    ) -> tuple[dict[str, int], str]:
        """把 pet_build 的 ev 写法解析成实际学习力。

        ★ 2026-11-04 新增。支持四种（逗号分隔，键支持中文简称）：
            atk=254    普通学习力（<=255 原样采用）
            atk=max    该项拉满（254）
            hp=1040    >255 视为「目标面板值」，反解出所需学习力
            rest=spd   把剩余学习力全给这一项

        为什么需要：南霜的 ev 写的是 `atk=max,sp_def=430,hp=1040,rest=spd`，
        那是**目标面板**（特防要 430、体力要 1040），不是学习力。
        旧解析把这些 >255 的数当非法丢掉，整只精灵按 0 学习力出面板。

        反解依据：每一项只取决于自己的学习力，
        面板 = _stat_value(base, talent, ev, mult, is_hp) + 刻印 + 套装/称号/目镜 + 战队年费
        所以对每个目标值单独二分/线性找最小 ev 即可，互不影响。

        返回 (ev_plan, 说明文字)。
        """
        items: list[tuple[str, str]] = []
        rest_key = ""
        for piece in str(spec or "").replace("，", ",").split(","):
            piece = piece.strip()
            if not piece or "=" not in piece:
                continue
            k, _, v = piece.partition("=")
            k = k.strip()
            v = v.strip().lower()
            if k == "rest":
                rest_key = self._CN2KEY.get(v, v)
                continue
            key = self._CN2KEY.get(k, k)
            if key in _STAT_KEYS:
                items.append((key, v))
        if not items and not rest_key:
            return {}, ""

        # 探针：ev=0 时拿到各项常量（刻印/套装/称号/目镜/战队/年费）与性格系数
        const: dict[str, dict] = {}
        try:
            probe = self.stat_view(
                petname, talent=talent, nature=nature, ev="0",
                mints=list(mints or []), suit=suit, title=title, eye=eye,
                team_skip=team_skip,
            )
            for r in probe.get("rows") or []:
                const[r["key"]] = r
        except Exception:
            const = {}

        plan: dict[str, int] = {}
        notes: list[str] = []
        for key, raw in items:
            cn = self._STAT_CN.get(key, key)
            if raw == "max":
                plan[key] = 254
                notes.append(f"{cn}拉满(254)")
                continue
            try:
                num = int(raw)
            except (TypeError, ValueError):
                continue
            if 0 <= num <= 255:
                plan[key] = num
                continue
            # >255 → 目标面板值，反解
            row = const.get(key)
            if not row:
                continue
            base = int(row["base"])
            mint = int(row.get("mint") or 0)
            ovl = int(row.get("overlay") or 0)
            flat = int(row.get("flat") or 0)
            mult = float(row.get("mult") or 1.0)
            is_hp = key == "hp"
            # ★ 体力目标含「体力上限药剂」加成（鱼片 2026-11-04：
            #   「加完体力上限之后是 1040 体」）。10 点上限是面板外的直接加法，
            #   反解时要先从目标里扣掉，否则会多要 20/4=5 点学习力档位差。
            target = num - (hpup if is_hp else 0)
            hit = None
            for ev in range(0, 253):
                val = self._stat_value(base, talent, ev, mult, is_hp)
                if val + mint + ovl + flat >= target:
                    hit = ev
                    break
            plan[key] = 252 if hit is None else hit
            notes.append(f"{cn}{num}→学习力{plan[key]}")

        if rest_key and rest_key in _STAT_KEYS:
            used = sum(plan.values())
            left = max(0, min(255, budget - used))
            plan[rest_key] = left
            notes.append(f"剩余{left}给{self._STAT_CN.get(rest_key, rest_key)}")

        return plan, "；".join(notes)


    def _preset_ev(self, pid: int, preset: str, style: str,
                   nature: str = "") -> dict[str, int]:
        """按预设生成学习力分配：**性格加成的那一项**吃 ev_table 极限值。

        ★ 2026-11-08 两轮修正（用户连点两次）：

          ① 第一轮：预设原先硬编码 252，没用 tools/ev_table.py 的极限值 ——
             唐三（伏尔格安 速138/攻154，末位 8/4）给 252+252+4=508，浪费 2 点。

          ② 第二轮：**能拿 254 的只有「被性格加成」的那一项**。
             面板公式保留小数（254/4=63.5），乘 1.1 后四舍五入多 1 点；
             而没被加成的项 252/4=63 本身就是整数满级，254 只是白费 2 点。
             实测（伏尔格安）：
               高速·开朗(+速)：atk 252→432 / atk 254→432（不变）｜ spd 252→432 / spd 254→433（+1）
               爆攻·固执(+攻)：atk 252→472 / atk 254→473（+1）｜ hp 252→572 / hp 254→572（不变）
             所以「爆体」预设（性格固执·加攻）该拿 254 的是**攻击**，不是体力。

        返回 {"spd": 254, "atk": 252, "hp": 4} 这种，合计尽量吃到 510。
        """
        plan = dict(self.EV_BY_PRESET.get(preset, {}).get(style)
                    or self.EV_BY_PRESET.get(preset, {}).get("*") or {})
        if not plan:
            return plan
        # 先定「谁吃极限值」：用户显式给的性格 > 预设推出来的性格
        #   NATURE_BY_STYLE 是 {"physical": {"爆攻": "固执", ...}} —— style 在外层！
        _nat = str(nature or "").strip() or (
            (self.NATURE_BY_STYLE.get(style) or {}).get(preset) or "")
        _up = self.NATURE_UP.get(_nat, "")
        _target = _up if (_up and _up in plan and plan[_up] >= 252) else None
        if _target is None:
            # 性格无加成（坦率这类）或加成项没拉满 → 退回预设名义主属性
            for _k in (self.PRESET_MAIN.get(preset) or ()):
                if _k in plan and plan[_k] >= 252:
                    _target = _k
                    break
        if _target is None and _up == "":
            return plan          # 坦率/无加成：全 252，别乱加
        st = self.pet_stats(pid) or {}
        CAP = 510
        if _target:
            _k = _target
            _base = int(st.get(_k) or 0)
            if not _base:               # 种族 0（无为觉者这类）：靠小数位凑面板
                plan[_k] = 254
            else:
                # 直接查内联表（2026-11-08：不再 import tools/ev_table.py）
                _lim = self.ev_limit(_base)
                if _lim:
                    if _base % 10 in (0, 5):
                        _others = sum(v for k2, v in plan.items() if k2 != _k)
                        if _others + 254 <= CAP:
                            _lim = max(int(_lim), 254)
                    plan[_k] = int(_lim)
        # 超预算时先压非目标项，还不够就把目标项降回预算内（按 4 的整数倍向下取）
        if sum(plan.values()) > CAP:
            for _k2 in plan:
                if _k2 != _target and plan[_k2] > 252:
                    plan[_k2] = 252
        _overflow = sum(plan.values()) - CAP
        if _overflow > 0 and _target:
            # 例：爆盾 防御种族 112（末位 2）极限 255，255+252+4=511
            #     → 目标项降到 510-252-4=254（254 仍比 252 多 0.5 级）
            _others = sum(v for k2, v in plan.items() if k2 != _target)
            _allow = CAP - _others
            if _allow < plan[_target]:
                plan[_target] = max(252, (_allow // 2) * 2)
        if sum(plan.values()) > CAP:      # 极端兜底：目标项也压到 252
            plan[_target or list(plan)[0]] = 252
        # 富余补给「没拉满」的那项，按 4 的整数倍
        _used = sum(plan.values())
        if _used < CAP:
            _minor = [k for k in plan if plan[k] < 252]
            if _minor:
                _add = ((CAP - _used) // 4) * 4
                if _add:
                    plan[_minor[0]] = plan.get(_minor[0], 0) + _add
        return plan


    def build_view(
        self,
        name: str,
        preset: str = "",
        *,
        vs: str = "",
        talent: int = 31,
        nature: str = "",
        ev: str = "",
        suit: str = "",
        title: str = "",
        eye: str = "",
        team_skip: str = "",
        force_preset: bool = False,
    ) -> dict[str, Any]:
        """一键配装：按预设选三刻印 + 算最终面板。

        vs 两种："" 常规 / "phys" 极限抗物理 / "spec" 极限抗特殊
        判定字段：empty_hint / ev_note / dir_cn

        ★ 2026-11-25（鱼片）：**默认值「爆体」不算"指定了方向"**。
          模型现在会主动填 preset="爆体"，以前一看 `_raw_preset` 非空就把 pet_build
          的专属配装压掉了 —— 结果所有有专属的精灵全出成通用爆体，必须跟它强调
          「专属」才出对的。现在只有**非默认方向**（爆攻/高速/爆盾/双刃…）才压专属。
          要在有专属的精灵身上**强制看预设表**（比如给用户做对照），传 force_preset=True。
        """
        view: dict = {
            "found": False, "name": name, "pid": None, "preset": preset,
            "style": "", "dir_cn": "", "mints": [], "nature": "",
            "ev_plan": {}, "ev_note": "", "stat": None,
            "empty_hint": None, "vs": vs,
        }
        # ★ 先过一遍别名（爆速→高速 / 物攻→爆攻 …），空值回落默认爆攻
        # ★ 2026-11-17：要记住「调用方到底传没传方向」—— 传了就该按那个方向挑，
        #   和 mint_view 同一套语义；没传才用 pet_build 的专属配装。
        _raw_preset = str(preset or "").strip()
        # ★ 2026-11-25：用户**明确**要某个方向时要能压过专属配装 —— 用「按/强制」前缀表达，
        #   例如「按爆体」「强制高速」。这样不用给工具加新参数（改 schema 容易踩坑 16），
        #   模型只要照 docstring 传「按爆体」即可。
        _force_by_word = False
        for _p0 in ("强制", "按"):
            if _raw_preset.startswith(_p0) and len(_raw_preset) > len(_p0):
                _raw_preset = _raw_preset[len(_p0):].strip()
                _force_by_word = True
                break
        _p = self.PRESET_ALIAS.get(_raw_preset, _raw_preset) or "爆体"
        if _p not in self.PRESET_MINTS:
            view["empty_hint"] = (
                f"预设没有「{preset}」。可选：{' / '.join(self.PRESET_MINTS)}"
            )
            return view
        preset = _p
        view["preset"] = preset
        # ★ 2026-11-25：**默认值「爆体」（含它的别名）不算"指定了方向"**。
        #   模型会主动填「爆体」，旧逻辑一见非空就把 pet_build 专属压掉，
        #   于是有专属的精灵全出成通用爆体。只有非默认方向才算"用户明确要"。
        _explicit_dir = bool(_raw_preset) and _raw_preset not in self.NO_DIRECTION_PRESETS
        if force_preset or _force_by_word:
            _explicit_dir = True
        hits = self.find_pets(name) if hasattr(self, "find_pets") else []
        if not hits:
            view["empty_hint"] = f"找不到精灵：{name}"
            return view
        pid, petname = hits[0]
        st = self.pet_stats(pid) or {}
        atk = int(st.get("atk") or 0)
        spa = int(st.get("sp_atk") or 0)

        # ★ 优先用精灵专属配装（pet_build 表）
        #   通用 PRESET_MINTS 只按物攻/特攻分两套，对无极（二角极差）、
        #   无为（三310）、玄武（双防向）全给错，必须让专属表覆盖。
        _own = self.pet_build(pid) if hasattr(self, "pet_build") else {}
        # ★ 2026-11-16：用户传了 mints 就用用户的；没传才用 pet_build 里的专属配装
        # ★ 2026-11-17：显式传了方向（爆攻/爆体…）就不再用专属配装 ——
        #   mint_view 一直是这个语义，build_view 原来不是，两个入口给不同刻印。
        if _own.get("mints") and _explicit_dir:
            # ★ 2026-11-17：显式方向压过了专属配装 → 把表里那套记下来，
            #   回执里要提示一句。否则群友会把「按方向重挑」的结果当成权威配置
            #   （无极爆攻 4582 vs 专属 4537，bot 就来问过是不是回归）。
            view["own_override"] = {
                "mints": list(_own["mints"]),
                "soulmod": str(_own.get("soulmod") or ""),
            }

        if _own.get("mints") and not _explicit_dir:
            view["found"] = True
            view["pid"] = pid
            view["pet_name"] = petname
            view["mints"] = list(_own["mints"])
            view["nature"] = nature or _own.get("nature") or "固执"
            view["preset"] = "专属"
            view["suit"] = suit or _own.get("suit") or ""
            view["title"] = title or _own.get("title") or ""
            view["eye"] = eye or _own.get("eye") or ""
            # ★ 2026-11-18：优先级改成「调用方传入 > pet_build 表里沉淀的 > 空」。
            #   原来只认表里的，导致 seer_build 的自动推断传不进来，
            #   和 seer_config_card 算出来的面板差 15（坑 25 的实例）。
            view["team_skip"] = (str(team_skip or "").strip()
                                 or (_own.get("team_skip") or "")
                                 # ★ 2026-11-25 鱼片：**统一按种族推断**。
                                 #   以前这里留空 = 六项战队全点，而 seer_build 那条路径
                                 #   会自动跳过非本攻 → 同一只孙悟空两条路径差 15
                                 #   （3359 全加 vs 3344 跳过特攻）。六项和差一点的根源就在这。
                                 or self.suggest_team_skip(name))
            view["soulmod"] = _own.get("soulmod") or ""
            _evs = str(_own.get("ev") or "").strip()
            # ★ 2026-11-04：pet_build 的 ev 支持「目标面板值」写法
            #   （南霜 atk=max,sp_def=430,hp=1040,rest=spd）。
            #   旧解析只认 0~255 的数字，430/1040 被当成非法直接丢掉，
            #   结果整只精灵按 0 学习力出面板（config_view 也是全 ev=0）。
            _plan, _plan_desc = self._resolve_ev_spec(
                petname, _evs,
                nature=view["nature"], talent=talent,
                mints=list(_own["mints"]),
                suit=view["suit"], title=view["title"], eye=view["eye"],
                team_skip=view["team_skip"],
                hpup=20,
            )
            if _plan:
                view["ev_plan"] = _plan
                _resolved = ",".join(f"{_k}={_v}" for _k, _v in _plan.items())
                view["ev_raw"] = _resolved       # config_view 优先用它
                view["ev_note"] = (
                    f"学习力（{sum(_plan.values())} 点）："
                    + "  ".join(
                        f"{self._STAT_CN.get(_k, _k)}{_v}" for _k, _v in _plan.items()
                    )
                    + (f"　｜原始写法：{_evs}" if _evs else "")
                )
            else:
                view["ev_raw"] = _evs
                view["ev_note"] = _evs or "未指定学习力"
            view["ev_spec_text"] = _evs     # 保留原始写法，便于展示/排查
            view["style"] = "own"
            view["dir_cn"] = _own.get("note") or "专属配装"
            # ★ 2026-11-04 补齐：这条分支提前 return，漏了通用分支才设的
            #   atk_base / spa_base，导致 seer_build 解析 pet_build 命中
            #   的精灵时抛 KeyError: 'atk_base'（南霜/无为/无极/天堂龙兽/
            #   修罗/玄武 六只全中）。这两个字段是调用方必读的，必须两边都设。
            view["atk_base"] = atk
            view["spa_base"] = spa
            view["stat"] = self.stat_view(
                petname,
                talent=talent,
                nature=view["nature"],
                ev=view.get("ev_raw") or "0",   # 用反解后的学习力，不是原始写法
                mints=list(_own["mints"]),
                suit=view["suit"],
                title=view["title"],
                eye=view["eye"],
                team_skip=view["team_skip"],
                hpup=20,                        # 顶配默认含体力上限药剂 +20
            )
            return view

        variants = self.PRESET_MINTS[preset]
        if "dual" in variants:
            style = "dual"
            names = variants["dual"]
        else:
            if abs(atk - spa) <= 10 and min(atk, spa) > 0:
                style = "dual"
            else:
                style = "physical" if atk >= spa else "special"
            names = variants.get(style) or variants.get("physical") or variants.get("special")

        natures = self.NATURE_BY_STYLE.get(style, {})
        nat = nature or natures.get(preset, "坦率")

        vs_key = str(vs or "").strip().lower()
        if vs_key and vs_key not in self.EV_MAX_AGAINST:
            view["empty_hint"] = f"vs 只支持 phys / spec，收到：{vs}"
            return view

        ev_plan: dict = {}
        ev_note = ""
        if not ev:
            if vs_key:
                ev_plan = dict(self.EV_MAX_AGAINST[vs_key])
                if not nature:
                    if vs_key == "phys":
                        nat = "顽皮" if style == "physical" else "大胆"
                    else:
                        nat = "慎重" if style == "physical" else "沉着"
                ev_note = (
                    f"对线特化（极限抗{self._VS_CN[vs_key]}）："
                    + "  ".join(f"{self._STAT_CN.get(kk, kk)}{vv}" for kk, vv in ev_plan.items())
                )
            else:
                # ★ 2026-11-08：主属性不再固定 252，改查 tools/ev_table.py 的极限值。
                #   原来硬编码 252 的后果：唐三（伏尔格安 速138→末位8、攻154→末位4，
                #   两个极限都是 254）高速预设给 252+252+4=508，**浪费 2 点学习力**；
                #   正确是 254+252+4=510 正好用满，且速度面板不变（254//4 == 252//4）。
                ev_plan = self._preset_ev(pid, preset, style, nature=nature)
                if ev_plan:
                    ev_note = f"学习力自动分配（{sum(ev_plan.values())} 点）：" + "  ".join(
                        f"{self._STAT_CN.get(kk, kk)}{vv}" for kk, vv in ev_plan.items())
            ev = ",".join(f"{kk}={vv}" for kk, vv in ev_plan.items()) if ev_plan else "0"

        view["found"] = True
        view["name"] = petname
        view["pid"] = pid
        view["style"] = style
        view["dir_cn"] = {"physical": "物攻向", "special": "特攻向", "dual": "双攻向"}[style]
        view["mints"] = list(names or [])
        view["nature"] = nat
        view["ev_plan"] = ev_plan
        view["ev_note"] = ev_note
        view["atk_base"] = atk
        view["spa_base"] = spa
        # ★ 2026-11-18：通用分支也要接 team_skip。
        #   上一版只改了专属分支（pet_build 有记录时走那条），
        #   谱尼/雷伊这类没记录的走通用分支，stat_view 根本没收到这个参数，
        #   于是 seer_build 比 seer_config_card 多算 15 点战队加成。
        _ts = (str(team_skip or "").strip() or view.get("team_skip")
               or self.suggest_team_skip(name))   # ★ 同上：通用分支也按种族推断
        view["team_skip"] = _ts
        view["stat"] = self.stat_view(
            petname, talent=talent, nature=nat, ev=ev,
            mints=list(names or []), suit=suit, title=title, eye=eye,
            team_skip=_ts,
        )
        return view


    def mint_view(self, name: str, preset: str = "", limit: int = 3) -> dict[str, Any]:
        """刻印推荐：按精灵种族自动判流派，给三刻印方案（同系列最多 2 个）。"""
        view: dict = {
            "found": False, "name": name, "pid": None,
            "style": "", "dir_cn": "", "mints": [], "note": "",
            "empty_hint": None,
        }
        hits = self.find_pets(name) if hasattr(self, "find_pets") else []
        if not hits:
            view["empty_hint"] = f"找不到精灵：{name}"
            return view
        pid, petname = hits[0]
        st = self.pet_stats(pid) or {}
        atk = int(st.get("atk") or 0)
        spa = int(st.get("sp_atk") or 0)
        # ★ 流派判定走 attack_orientation（2026-11-06 接上）
        #   旧逻辑只看种族差 ≤10 判双攻，和 attack_orientation 那套
        #   （技能表 + 双攻和机制）是两套并行逻辑，会打架：
        #     玄武 攻100/特攻95 差 5 → 旧逻辑判「双攻」，可技能表是
        #     物理9条(最高160) vs 特殊4条(最高130)，纯物攻精灵，
        #     特攻完全是废项 —— 正是 attack_orientation 注释里举的例子。
        #   修罗铠甲/天启星魂这种真双攻靠「双攻值之和」词条识别，
        #   种族相等只是巧合。
        _or = self.attack_orientation(pid) or {}
        style = str(_or.get("orient") or "")
        if style == "mixed":
            style = "dual"
        if style not in ("physical", "special", "dual"):
            # 兜底：技能表取不到（新精灵/无技能数据）才退回种族差
            style = "dual" if (abs(atk - spa) <= 10 and min(atk, spa) > 0) else (
                "physical" if atk >= spa else "special")
        dir_cn = {"physical": "物攻向", "special": "特攻向", "dual": "双攻向"}[style]
        want = preset or "爆体"
        # ★ 双攻型默认走「双刃」预设（2026-11-06 补）
        #   "爆攻"/"爆体"/"爆盾"/"高速" 都只有 physical/special 两档，
        #   双攻型精灵会 fallback 到 physical，等于给它配了单攻印 ——
        #   修罗铠甲（技能词条「双攻值之和」）本该吃双刃印，却拿到物攻方案。
        if not preset and style == "dual":
            want = "双刃"

        # ★ 2026-11-18：**优先用 pet_build 表里手工调过的配装**。
        #   鱼片指出「这些规则都已经在里面了」—— 确实：
        #     · 无极圣武：瓏·寅勇×2 + 星辉·相伴（二角攻体，拉大双攻差）
        #     · 玄武    ：刑天·威临×2 + 黄金残影·信仰（双防 65/65）
        #     · 无为觉者：螭吻×2 + 帝皇·无极（三件都要总和 310）
        #     · 天堂极龙兽：创造×2 + 赑屃（体力 135 档）
        #   这些是手工调过的（连学习力给 254 而不是 252 都写了），
        #   比 PRESET_MINTS 那套通用表准得多。原来 mint_view 压根不读它。
        #   只在**没传 preset** 时用（传了就说明调用方明确要那个方向）。
        if not preset:
            try:
                _own = self.pet_build(pid) or {}
                _m = _own.get("mints")
                # ★ pet_build() 返回的 mints 已经是 list（不是逗号串），
                #   这里要判类型，否则会把 list 再 split 一次变成嵌套。
                if isinstance(_m, (list, tuple)):
                    _own_mints = [str(x).strip() for x in _m if str(x).strip()]
                else:
                    _own_mints = [x.strip() for x in str(_m or "").split(",") if x.strip()]
            except Exception:  # noqa: BLE001
                _own_mints = []
            if _own_mints:
                view.update({
                    "found": True, "name": petname, "pid": pid,
                    "style": style,
                    "dir_cn": dir_cn,
                    "mints": _own_mints[:limit],
                    "preset": "专属",
                    "note": (
                        (f"【专属配装·{_own.get('soulmod') or '手工调过'}】"
                         if _own.get("soulmod")
                         else "【专属配装·手工调过】")
                        + (str(_own.get("note"))[:110] if _own.get("note") else "")
                    ),
                    "from_build": True,
                })
                return view

        # ★ 2026-11-18：吃「六项之和」的魂印精灵，按总和挑刻印。
        #   鱼片指出：无为觉者这类「所有能力值变为总和的一半」的精灵，
        #   310 的双攻刻印（螭吻 / 帝皇·无极）才是最优，按单维度挑就挑不到。
        _eat_sum = False
        try:
            _sm = self.detect_soulmod(petname) or {}
            _eat_sum = bool(_sm.get("average"))
        except Exception:  # noqa: BLE001
            _eat_sum = False
        if _eat_sum:
            want = "双刃"
            variants = self.PRESET_MINTS.get("双刃", {})
            names = list(variants.get("average") or [])
            view.update({
                "found": True, "name": petname, "pid": pid,
                "style": style,
                "dir_cn": dir_cn,
                "mints": names[:limit],
                "preset": want,
                "note": (
                    (f"种族 攻{atk}/特攻{spa}（魂印拉平型，判不出流派）；"
                     if not atk and not spa
                     else f"种族 攻{atk}/特攻{spa} → {dir_cn}；")
                    + "魂印吃六项之和 → 按**总和**挑刻印，"
                    "同系列最多 2 个，所以「总和最高×2 + 次高」"
                ),
                "eat_sum": True,
            })
            return view

        variants = self.PRESET_MINTS.get(want, {})
        names = (variants.get(style) or variants.get("physical")
                 or variants.get("special") or variants.get("dual") or [])
        view.update({
            "found": True, "name": petname, "pid": pid,
            "style": style,
            "dir_cn": dir_cn,
            "mints": list(names)[:limit],
            "preset": want,
            "note": (
                f"种族 攻{atk}/特攻{spa} → {dir_cn}；"
                f"预设「{want}」；同系列最多装 2 个，所以「该维度最高×2 + 另一系列一个」"
            ),
        })
        return view


    # ────────────────────────────────────────────────────────────
    # 语义层：config_view —— 配置图（图鉴卡片）需要的数据
    #
    # 布局对照手册 app 的「配置计算器」导出图：
    #   左栏：头像 / 额外数值(战队+额外) / 立绘 / 名字 / 套装 / 目镜 / 称号
    #   右栏：基础属性(等级-学习力-天赋-体力上限-性格-特性) / 战斗属性 / 装备刻印
    # 本方法只产出数据，排版交给 HTML 模板。
    # ────────────────────────────────────────────────────────────
    _TEAM_MAX = {"hp": 30, "sp_atk": 15, "atk": 15, "def": 15, "sp_def": 15, "spd": 10}


    # ★ 同时收全称和简称（2026-11-03 补）
    #   之前只认全称，写「攻」「速」「体」会**静默失效**（team_skip 完全不生效），
    #   排查时极难发现 —— 战队合计仍显示满值，只是那一项没被扣掉。
    _CN2KEY = {
        "攻击": "atk", "攻": "atk",
        "防御": "def", "防": "def",
        "特攻": "sp_atk",
        "特防": "sp_def",
        "速度": "spd", "速": "spd",
        "体力": "hp", "体": "hp",
    }


    @classmethod
    def _parse_bonus_text(cls, text: str) -> dict[str, int]:
        """从套装/称号这类自然语言 desc 里抽**面板加成**。

        ★ 不能贪心匹配。晨曦之星战甲原文：
          「背包内所有精灵速度、体力+60，…忽略对手10点速度；…攻击伤害提升10%…」
          贪心匹配会把「忽略对手10点速度」的 10 当成「攻击+10」，
          把「攻击伤害提升10%」也当成「攻击+10」—— 而真正的面板加成只有 速度/体力+60。

        做法：从「+数字」往前扫，收集紧邻的属性名（允许顿号/空格连接），
        扫到非属性名就停。这样「背包内所有精灵速度、体力+60」能正确拿到 速度+60 体力+60，
        而「忽略对手10点速度」因为数字后面是「点」，直接排除。
        """
        out: dict[str, int] = {}
        s = str(text or "")
        if not s:
            return out
        pairs = [("特攻", "sp_atk"), ("特防", "sp_def"), ("攻击", "atk"),
                 ("防御", "def"), ("速度", "spd"), ("体力", "hp")]
        # 数字后面不能是「点/%/回合/次/层/级」
        pat = re.compile(r"\+\s*(\d+)(?!\s*[%点回次层级别])")
        for m in pat.finditer(s):
            num = int(m.group(1))
            # 往前扫属性名
            head = s[:m.start()]
            consumed = 0
            found: list[str] = []
            while True:
                tail = head[:len(head) - consumed]
                hit = None
                for cn, key in pairs:
                    if tail.endswith(cn):
                        hit = (cn, key)
                        break
                if not hit:
                    # 允许跳过顿号/空格
                    tail2 = tail.rstrip("、 \u3000")
                    if tail2 != tail:
                        consumed = len(head) - len(tail2)
                        continue
                    break
                cn, key = hit
                if key not in found:
                    found.append(key)
                consumed += len(cn)
            if found:
                for key in found:
                    out[key] = num
        return out


    def lookup_suit(self, name: str) -> dict:
        """套装逐项加成：**先读 suit_bonus_attr 表**，表里没有才回退正则解析描述。

        ★ 2026-11-16 修（鱼片问「圣芒能不能到一千」时暴露）：
          原来只靠 `_parse_bonus_text(desc)` 解析那句中文，而圣芒佑界套装
          写的是「己方精灵体力+100点，其他能力+80点」——
          正则只解出 hp:10，**真实属性是 攻80 防80 特攻80 特防80 速80 体100（500）**。
          同文件里 lookup_title / lookup_eyepiece 都是读表的，只有套装走文本解析，
          早期以为套装只有文本，后来 attr 表补齐了但这里没跟上。
        """
        rows = self._q(
            "select s.id, s.name, b.desc, "
            "a.atk, a.def, a.sp_atk, a.sp_def, a.spd, a.hp "
            "from suit s "
            "left join suit_bonus b on b.id=s.id "
            "left join suit_bonus_attr a on a.id = b.attribute_id "
            "where s.name = ? or s.name like ? limit 1", (name, "%" + name + "%")
        )
        if not rows:
            return {}
        r = rows[0]
        rid, rname, desc = r[0], r[1], str(r[2] or "")
        vals = {"atk": int(r[3] or 0), "def": int(r[4] or 0),
                "sp_atk": int(r[5] or 0), "sp_def": int(r[6] or 0),
                "spd": int(r[7] or 0), "hp": int(r[8] or 0)}
        if any(vals.values()):
            return {"id": rid, "name": rname, "text": desc, "vals": vals,
                    "total": sum(vals.values())}
        # 老套装没有属性行 → 回退正则（至少能拿到一部分）
        return {"id": rid, "name": rname, "text": desc,
                "vals": self._parse_bonus_text(desc)}


    def lookup_title(self, name: str) -> dict:
        """称号：title_part → title_attr_bonus（六项数值）。"""
        rows = self._q(
            "select t.id, t.name, b.atk, b.def, b.sp_atk, b.sp_def, b.spd, b.hp "
            "from title_part t left join title_attr_bonus b on b.id = t.id "
            "where t.name = ? or t.name like ? order by t.id limit 1",
            (name, "%" + name + "%"),
        )
        if not rows:
            return {}
        r = rows[0]
        vals = {"atk": int(r[2] or 0), "def": int(r[3] or 0),
                "sp_atk": int(r[4] or 0), "sp_def": int(r[5] or 0),
                "spd": int(r[6] or 0), "hp": int(r[7] or 0)}
        return {"id": r[0], "name": r[1], "vals": vals, "total": sum(vals.values())}


    def lookup_eyepiece(self, name: str) -> dict:
        """目镜：equip → bonus_id → equip_bonus_attr（六项数值）。"""
        rows = self._q(
            "select e.id, e.name, b.atk, b.def, b.sp_atk, b.sp_def, b.spd, b.hp "
            "from equip e left join equip_bonus_attr b on b.id = e.bonus_id "
            "where (e.name = ? or e.name like ?) limit 1",
            (name, "%" + name + "%"),
        )
        if not rows:
            return {}
        r = rows[0]
        vals = {"atk": int(r[2] or 0), "def": int(r[3] or 0),
                "sp_atk": int(r[4] or 0), "sp_def": int(r[5] or 0),
                "spd": int(r[6] or 0), "hp": int(r[7] or 0)}
        return {"id": r[0], "name": r[1], "vals": vals, "total": sum(vals.values())}


    # ── 魂印派生：全库唯一的「算不算、算哪种」决策点 + 应用点（2026-11-17 十号鱼）──
    # 为什么单独抽出来：
    #   2026-11-17 八号鱼把四种派生搬进 stat_view，用自己编的配装去验，
    #   验出来的期望是假的，于是整段回滚。**代码本身没错，错的是验证口径。**
    #   回滚的后果是 stat_view 不算派生、config_view 算 —— 同一只精灵两个入口
    #   差到 3868（无为觉者 1934 vs 5802），这就是坑 25 的第 N 次重演。
    # 现在的分工（谁也别再自己写一遍）：
    #   ① resolve_soulmod   决定「这只精灵按哪种派生算」：显式 > 字符串 > pet_build > 魂印原文
    #   ② parse_soulmod_str 把「均分 / 双攻差5 / 体力20 / 双防15」解析成四个数值
    #   ③ _apply_soulmod    把派生写进 battle（四个分支原样搬自 config_view，那里有实例验证）

    _SOULMOD_OFF = {"", "无", "不算", "关", "关掉", "0", "-", "none", "None", "off"}


    def parse_soulmod_str(self, raw: Any) -> dict:
        """「均分 / 双攻差5 / 体力20 / 双防15」→ 四个数值参数。

        判断顺序是死的（双防 > 均分 > 双攻差 > 体力）：
        「双防15」也带数字，落到体力分支会被当成 pct=0.15（这个坑踩过）。
        空串 / 「无」→ 全部归零。
        """
        out = {"soulmod_pct": 0.0, "soulmod_atk_diff": 0,
               "soulmod_average": False, "soulmod_double_def_pct": 0.0}
        s = str(raw or "").strip()
        if not s or s in self._SOULMOD_OFF:
            return out
        m = None
        if "双防" in s or "转化" in s:
            m = re.search(r"(\d+(?:\.\d+)?)", s)
            if m:
                v = float(m.group(1))
                out["soulmod_double_def_pct"] = v / 100.0 if v > 1 else v
        elif "均分" in s or "总和" in s:
            out["soulmod_average"] = True
        elif "双攻差" in s or "英雄之耀" in s:
            m = re.search(r"(\d+)", s)
            out["soulmod_atk_diff"] = int(m.group(1)) if m else 5
        else:
            m = re.search(r"(\d+(?:\.\d+)?)", s)
            if m:
                v = float(m.group(1))
                out["soulmod_pct"] = v / 100.0 if v > 1 else v
        return out


    def resolve_soulmod(self, pet: Any, raw: Any = None, *,
                        soulmod_pct: float = 0.0,
                        soulmod_atk_diff: int = 0,
                        soulmod_average: bool = False,
                        soulmod_double_def_pct: float = 0.0) -> dict:
        """决定「这只精灵算哪种魂印派生」。**这是全库唯一的决策点。**

        优先级（坑 25：同一个判断只许写一处）：
          ① 显式数值参数有任意一个非零 → 就用它们
          ② raw 字符串：None = 没指定（往下走）；""/"无" = 明确不算派生
          ③ pet_build.soulmod ── 手工调过的记录，权威
          ④ detect_soulmod ── 从魂印原文自动认
          ⑤ 都没有 → 不算

        返回四个数值 + src（说明这条从哪来，回执里要用）。
        """
        _exp = {
            "soulmod_pct": float(soulmod_pct or 0.0),
            "soulmod_atk_diff": int(soulmod_atk_diff or 0),
            "soulmod_average": bool(soulmod_average),
            "soulmod_double_def_pct": float(soulmod_double_def_pct or 0.0),
        }
        if any(_exp.values()):
            _exp["src"] = "参数"
            return _exp

        s = None if raw is None else str(raw).strip()
        if s is not None:
            if s in self._SOULMOD_OFF:
                _z = self.parse_soulmod_str("")
                _z["src"] = "关闭"
                return _z
            _got = self.parse_soulmod_str(s)
            _got["src"] = f"参数「{s}」"
            return _got

        pid = None
        petname = ""
        try:
            if isinstance(pet, int):
                pid = pet
            else:
                petname = str(pet or "")
                _hits = self.find_pets(petname)
                pid = _hits[0][0] if _hits else None
        except Exception:  # noqa: BLE001
            pid = None

        # ③ pet_build 的权威记录
        if pid:
            try:
                own = self.pet_build(pid) or {}
                _own_s = str(own.get("soulmod") or "").strip()
                if _own_s:
                    _got = self.parse_soulmod_str(_own_s)
                    _got["src"] = f"pet_build「{_own_s}」"
                    return _got
                petname = str(own.get("pet_name") or own.get("name") or petname or "")
            except Exception:  # noqa: BLE001
                pass
        if not petname and pid:
            try:
                _r = self._q("select name from pet where id = ?", (pid,))
                petname = str(_r[0][0] or "") if _r else ""
            except Exception:  # noqa: BLE001
                petname = ""
        # ④ 魂印原文
        if petname:
            try:
                auto = self.detect_soulmod(petname) or {}
            except Exception:  # noqa: BLE001
                auto = {}
            _z = self.parse_soulmod_str("")
            _z["src"] = ""
            if auto.get("average"):
                _z["soulmod_average"] = True
                _z["src"] = "魂印原文·总和均分"
            elif auto.get("double_def_pct"):
                _z["soulmod_double_def_pct"] = float(auto["double_def_pct"])
                _z["src"] = "魂印原文·双防转化"
            elif auto.get("pct"):
                _z["soulmod_pct"] = float(auto["pct"])
                _z["src"] = "魂印原文·体力换属性"
            elif auto.get("atk_diff_flag"):
                _z["soulmod_atk_diff"] = 5
                _z["src"] = "魂印原文·英雄之耀（按 5 层）"
            return _z
        _z = self.parse_soulmod_str("")
        _z["src"] = ""
        return _z


    def _apply_soulmod(self, battle: list[dict], sm: dict) -> list[str]:
        """把魂印派生就地写进 battle（每项用 "key" / "value"），返回说明行。

        四个分支原样搬自 config_view（那里的实例注释都保留着），
        顺序不能动：体力换属性 → 英雄之耀 → 总和均分 → 双防转化。
        ★ 总和均分是「每项变 S/2」，双防转化是「双防之和的 X%」加到速度外五项 ——
          两个都是对**已经算完的面板**动手，所以必须在最后。
        """
        notes: list[str] = []
        if not battle:
            return notes
        # ⑧ 体力换属性：消耗体力上限的 N%，其他五项各加等量
        #    实例·天堂极龙兽「消耗20%的体力上限并提升其他能力值等量数值」
        #    裸 1249/551/382/285/382/415 → 1249×20%=249 → 战内 1000/800/631/534/631/664
        _pct = float(sm.get("soulmod_pct") or 0.0)
        if _pct > 0:
            _hp_row = next((b for b in battle if b["key"] == "hp"), None)
            if _hp_row:
                _cut = int(_hp_row["value"] * _pct + 1e-9)   # 向下取整
                _old = int(_hp_row["value"])
                _hp_row["value"] = _old - _cut
                for b in battle:
                    if b["key"] != "hp":
                        b["value"] = b["value"] + _cut
                notes.append(
                    f"魂印派生：体力上限 {_old} × {_pct:.0%} = {_cut}"
                    f"（体力 −{_cut}，其余五项各 +{_cut}）"
                )
        # ⑧.5 英雄之耀：双攻差 × 15% × 层数 → 加到体力/防御/特防/速度
        #    实例·无极圣武「双攻差 724-216=508，508×15%×5层=381」
        _n = int(sm.get("soulmod_atk_diff") or 0)
        if _n:
            _by = {b["key"]: b for b in battle}
            _d = (int(_by["atk"]["value"]) - int(_by["sp_atk"]["value"])
                  if ("atk" in _by and "sp_atk" in _by) else 0)
            _gain = int(abs(_d) * 0.15 * _n + 1e-9)
            if _gain:
                for _k in ("hp", "def", "sp_def", "spd"):
                    if _k in _by:
                        _by[_k]["value"] += _gain
                notes.append(
                    f"英雄之耀 {_n} 层：双攻差 {abs(_d)} × 15% × {_n} = {_gain}"
                )
                notes.append("__CONT__加到体力 / 防御 / 特防 / 速度，双攻本身不变")
        # ⑧.6 总和均分：每项变成「六项之和 / 2」
        #    实例·无为觉者「战斗开始时，自身所有能力值变为所有能力值之和的一半」
        #    ★是每项变 S/2（总和 S → 3S），不是「总和变 S/2 再均分」
        if sm.get("soulmod_average"):
            _S = sum(b["value"] for b in battle)
            _half = _S // 2
            for b in battle:
                b["value"] = _half
            notes.append(f"魂印·总和均分：六项之和 S={_S} → 每项 = S/2 = {_half}")
            # ★ S 为奇数时 floor(S/2) 丢 1 点，六项和 = 6×floor(S/2)，与 3S 可能差 3 点
            notes.append(
                "__CONT__六项各变 %d，六项和 = %d（S 为奇数时 floor 会丢位）"
                % (_half, _half * 6)
            )
        # ⑧.7 双防转化：自身双防值的 X% 提升至「速度外」的能力值
        #    实例·镇世神岳·玄武 #4995「双防值的15%提升至速度外的能力值」
        #    口径：先用**含刻印装备加成后**的防御+特防，×X% 向下取整，
        #          然后同量加到 攻/防/特攻/特防/体 五项（速度不加）
        _ddef = float(sm.get("soulmod_double_def_pct") or 0.0)
        if _ddef:
            _d = next((b["value"] for b in battle if b["key"] == "def"), 0)
            _sd = next((b["value"] for b in battle if b["key"] == "sp_def"), 0)
            _sf = _d + _sd
            _gain = int(_sf * _ddef)
            if _gain > 0:
                for b in battle:
                    if b["key"] != "spd":          # 速度外的能力值
                        b["value"] += _gain
                notes.append(
                    f"魂印·双防转化：双防 {_d}+{_sd}={_sf} × {_ddef:.0%} = {_gain}"
                )
                notes.append("__CONT__同量加到 攻/防/特攻/特防/体 五项，速度不加")
        return notes


    def detect_soulmod(self, name: str) -> dict:
        """从魂印原文自动识别派生类型（优先读离线预编译 idx_soulmod，未建索引时回落实时解析）。

        已确认的四种（见 facts）：
          · 「消耗X%的体力上限并提升自身的其他能力值等量的数值」→ pct（天堂极龙兽）
          · 「自身所有能力值变为所有能力值之和的一半」        → average（无为觉者）
          · 「双防值X%提升至速度外的能力值」                   → double_def_pct（玄武）
          · 「英雄之耀」+ 双攻差                              → atk_diff_flag（无极圣武，层数需外部给）
        识别不出返回 {}。
        """
        out: dict = {}
        try:
            hits = self.find_pets(name)
            if not hits:
                return out
            pid = hits[0][0]
            # 优先走 O(1) 离线预编译索引（支持人工覆盖层）
            compiled_fn = getattr(self, "compiled_soulmod", None)
            if callable(compiled_fn):
                cached = compiled_fn(pid)
                if cached is not None:
                    return dict(cached)
            rows = self._q(
                "select s.desc from petsoulmarklink l "
                "join soulmark s on s.id = l.soulmark_id where l.pet_id = ?", (pid,)
            )
            text = " ".join(str(r[0] or "") for r in rows)
            if not text:
                return out
            try:
                from .build_index import parse_soulmod_from_desc
            except ImportError:
                from kb_core.build_index import parse_soulmod_from_desc  # type: ignore[no-redef]
            return parse_soulmod_from_desc(text)
        except Exception:
            pass
        return out


    def attack_orientation(self, pet_id: int) -> dict:
        """判断精灵是物攻型、特攻型还是双攻型 —— **查技能表，不看种族值**。

        返回 {orient, phys_cnt, spec_cnt, phys_max, spec_max, why}

        ★ 为什么不能看种族值：玄武 攻100 特攻95 看着接近，
          但技能表是 物理10条(最高160/150×4) vs 特殊4条(最高130) —— 纯物攻精灵，
          特攻完全是废项。按种族差 5 点根本看不出这个。
        """
        try:
            rows = self._q(
                "select s.power, sc.name from skillinpetorm l "
                "join skill s on s.id = l.skill_id "
                "left join skill_category sc on sc.id = s.category_id "
                "where l.pet_id = ? and s.power > 0", (pet_id,)
            )
        except Exception:
            return {}
        phys = [int(r[0] or 0) for r in rows if r[1] == "物理攻击"]
        spec = [int(r[0] or 0) for r in rows if r[1] == "特殊攻击"]
        if not phys and not spec:
            return {}
        pmax = max(phys) if phys else 0
        smax = max(spec) if spec else 0
        # ★ 判据（2026-11-03 校正）：
        #   物理最高威力 >= 特殊最高威力 AND 物理条数 >= 特殊条数 → 物攻型
        #   反过来 → 特攻型；两边完全相等 → 双攻型
        #   之前用「加权分 ×1.5」太严，玄武（物理9条160 vs 特殊4条130）会被判 mixed。
        # ★ 先查「双攻和」机制（2026-11-03 修罗铠甲实例）
        #   修罗铠甲三个攻击技能都带：
        #     「将自身攻击、特攻值之和作为攻击、特攻值进行伤害计算」
        #   → 它的伤害吃「双攻和」，双刃刻印才是对的。
        #   但它物理技能 2 条(160) vs 特殊 1 条(150)，只按条数会判成物攻精灵。
        dual_mech = ""
        try:
            # ① 技能词条求和（修罗铠甲）
            hints = self._q(
                "select u.info from skillinpetorm l "
                "join skilleffectlink e on e.skill_id = l.skill_id "
                "join skill_effect_in_use u on u.id = e.effect_in_use_id "
                "where l.pet_id = ? and u.info like ?", (pet_id, "%攻击、特攻值之和%")
            )
            if hints:
                dual_mech = "skill"
            else:
                # ② 魂印求和（星辰万象·天启星魂 #4677）
                sm = self._q(
                    "select s.desc from petsoulmarklink l "
                    "join soulmark s on s.id = l.soulmark_id "
                    "where l.pet_id = ? and s.desc like ?",
                    (pet_id, "%双攻值视为二者之和%")
                )
                if sm:
                    dual_mech = "soul"
                else:
                    # ③ 魂印拉平（天启星魂 #3661）
                    #   「攻击和特攻等于其中较高的一项」→ 给单攻印时另一边跟着涨
                    #   facts：天启星魂 #3661 应走单特攻印，不是双刃
                    sm2 = self._q(
                        "select s.desc from petsoulmarklink l "
                        "join soulmark s on s.id = l.soulmark_id "
                        "where l.pet_id = ? and s.desc like ?",
                        (pet_id, "%等于其中较高的一项%")
                    )
                    if sm2:
                        dual_mech = "flatten"
        except Exception:
            pass

        pc, sc_ = len(phys), len(spec)
        if dual_mech == "flatten":
            # 拉平型：拉平后双攻相同，所以「种族高的那项」决定单攻印方向
            _st = self.pet_stats(pet_id) or {}
            atk0 = int(_st.get("atk") or 0)
            spa0 = int(_st.get("sp_atk") or 0)
            if atk0 > spa0:
                orient = "physical"
            elif spa0 > atk0:
                orient = "special"
            else:
                orient = "dual"
        elif dual_mech:
            # 求和机制 → 判双攻（除非只有一种攻击技能）
            if pc and sc_:
                orient = "dual"
            else:
                orient = "physical" if pc else "special"
        elif pmax >= smax and pc >= sc_:
            orient = "physical" if (pmax > smax or pc > sc_) else "mixed"
        elif smax >= pmax and sc_ >= pc:
            orient = "special"
        else:
            orient = "mixed"
        _why = "物理%d条(最高%d) vs 特殊%d条(最高%d)" % (len(phys), pmax, len(spec), smax)
        if dual_mech == "skill":
            _why += "；技能词条含「双攻值之和」（双刃印收益）"
        elif dual_mech == "soul":
            _why += "；魂印「双攻值视为二者之和」（双刃印收益）"
        elif dual_mech == "flatten":
            _why += "；魂印「双攻等于较高的一项」→ 走单攻印，别用双刃"
        return {"orient": orient, "phys_cnt": len(phys), "spec_cnt": len(spec),
                "phys_max": pmax, "spec_max": smax,
                "dual_mech": dual_mech, "why": _why}


    def pick_nature_by_ev(self, pet_id: int, ev: str, fallback: str = "") -> dict:
        """按学习力侧重挑性格。用户没说性格时用。

        返回 {nature, reason, up, down}

        ★ 判据：
          ① 解析学习力，找主刷项
          ② 主刷项与其他项的差 <= 20 → 视为「均衡型」，不硬改，返回 {}
             （双防拉满的精灵加哪个都一样，总和不变）
          ③ 否则选「加主刷项」的性格，减项取该精灵种族最低且没刷的项

        ★ 为什么均衡型不硬改：性格加成作用在「裸值×1.1」，
          而裸值里种族×2 占大头。双防都刷满时，加防或加特防对总和影响相同。
        """
        import re as _re6
        alias = {"攻": "atk", "防": "def", "特攻": "sp_atk", "特防": "sp_def",
                 "速": "spd", "体": "hp"}
        evmap: dict[str, int] = {}
        for piece in str(ev or "").replace("，", ",").split(","):
            if "=" not in piece:
                continue
            kk, _, vv = piece.partition("=")
            kk = alias.get(kk.strip(), kk.strip())
            vv = vv.strip()
            if kk in ("atk", "def", "sp_atk", "sp_def", "spd", "hp") and vv.isdigit():
                evmap[kk] = evmap.get(kk, 0) + int(vv)
        if not evmap:
            return {}
        # ★ 排除 hp：25 种性格里没有「体力+10%」的，top 选到 hp 就永远推不出性格。
        #   实例：sp_def=252,hp=252 → top 若选 hp，会返回空（不换性格），
        #         实际该选 sp_def → 慎重。
        _cand_keys = [k for k in evmap if k != "hp"]
        if not _cand_keys:
            return {}
        top = max(_cand_keys, key=lambda k: evmap[k])
        # ★ others 也要排除 hp：否则 sp_def=252,hp=252 会误判成「并列」
        #   （hp 252 会把 max(others) 顶到 252，和 top 相等 → 误返回 {}）
        others = [v for k, v in evmap.items() if k != top and k != "hp"]
        # ★ 阈值不能用 20：「特防253 防252」差 1 点也该跟着改。
        #   实测玄武：特防253 + 慎重(特防+10%) = 双防合计 1548
        #             特防253 + 顽皮(防+10%)   = 1547
        #   原因是 253/4 = 63.25 的小数被 ×1.1 放大后多跨一格。
        #   只有「当场并列最大」才判均衡（此时加哪个确实一样）。
        if others and evmap[top] == max(others) and len(evmap) > 1:
            return {}                       # 真并列，别动
        if evmap[top] < 100:
            return {}                       # 主刷项也没刷多少，不算侧重

        # 该精灵种族，用来选减项
        try:
            st = self.pet_stats(pet_id) or {}
        except Exception:
            st = {}
        stats = {k: int(st.get(k) or 0) for k in ("atk", "def", "sp_atk", "sp_def", "spd", "hp")}

        # 候选性格：加 top 的所有性格
        cands = [(nm, pair) for nm, pair in self._NATURE_TABLE.items() if pair[0] == top]
        if not cands:
            return {}
        # ★ 减项打分（2026-11-03 用户校正）
        #   ① 废项打折：与主攻类型相反的那项减了不亏
        #      玄武是物攻型（技能表 物理10 vs 特殊4），减特攻代价最低
        #   ② 速度不再硬编码 +40：只有种族 >110 的高速精灵才扣分
        #      玄武速度种族 90、魂印也不加速 → 减速不亏（但也别主动去减）
        #   ③ 减主攻项 = 自杀
        orient = (self.attack_orientation(pet_id) or {}).get("orient", "")

        def down_cost(pair):
            dn = pair[1]
            if dn == top:
                return 9999
            if evmap.get(dn, 0) > 0:
                return 9998                 # 刷了的不能减
            base = float(stats.get(dn, 0))
            # ① 废项打折
            if orient == "physical" and dn == "sp_atk":
                base *= 0.3
            elif orient == "special" and dn == "atk":
                base *= 0.3
            # ② 主攻项不能减
            elif orient == "physical" and dn == "atk":
                base += 999
            elif orient == "special" and dn == "sp_atk":
                base += 999
            # ③ 速度只在高速精灵身上扣分
            if dn == "spd":
                spd_base = stats.get("spd", 0)
                if spd_base > 110:
                    base += 50
                elif spd_base > 95:
                    base += 20
                # 低于 95 的慢速精灵，减速基本无感
            if dn == "hp":
                base += 60                  # 减体力最亏
            return base
        best = min(cands, key=lambda x: down_cost(x[1]))
        nat, pair = best
        if nat == fallback:
            return {}
        _o = self.attack_orientation(pet_id) or {}
        _why = ""
        if _o.get("why"):
            _why = "；减%s（%s）" % (
                self._DIR_CN.get(pair[1], pair[1]), _o["why"])
        return {"nature": nat, "up": pair[0], "down": pair[1],
                "reason": "学习力主刷%s(%d)，选加%s的性格「%s」%s" % (
                    self._DIR_CN.get(top, top), evmap[top],
                    self._DIR_CN.get(top, top), nat, _why)}


    def suggest_team_skip(self, name: str, nature: str = "", ev: Any = 0) -> str:
        """按精灵**种族定位**推断战队该跳过哪一项。

        ★ 判断顺序（2026-11-03 校准，实测反推确认）：
          ① 种族攻/特攻全 0（魂印拉平型，如无为觉者）→ 不跳
          ② |攻-特攻| <= 10 → 双攻型 → **不跳**（六项全点）
             实例：天堂极龙兽 攻110/特攻110，facts 明确写「满战队」，
             它虽然刷了攻击学习力，战队仍六项全点。
          ③ 攻 > 特攻 +10 → 物攻向 → 跳「特攻」（南霜 148/70、无极圣武 125/80）
          ④ 特攻 > 攻 +10 → 特攻向 → 跳「攻击」

        ★ 不看学习力：刷攻击学习力不代表战队要跳特攻
          （天堂极龙兽就是反例，之前按学习力判错过一次）。
        ★ 性格只作辅助：种族判定不出时才用。
        """
        try:
            hits = self.find_pets(name)
            if not hits:
                return ""
            st = self.pet_stats(hits[0][0]) or {}
            atk = int(st.get("atk") or 0)
            spa = int(st.get("sp_atk") or 0)

            # ① 种族全 0
            if not atk and not spa:
                return ""

            # ② 双攻型：差值 <=10 不跳
            if abs(atk - spa) <= 10:
                return ""

            # ③④ 明显偏向
            if atk > spa:
                return "特攻"
            if spa > atk:
                return "攻击"
            return ""
        except Exception:
            return ""


    def check_mints(self, mints: list[str]) -> dict:
        """严格校验刻印名。返回 {ok: [...], bad: [...], hints: [...]}。

        为什么需要：之前 LLM 写错刻印名时只是 warn 一句就继续，
        结果图上少装两个刻印，面板全错。
        """
        ok, bad = [], []
        for mn in (mints or []):
            s = str(mn or "").strip()
            if not s:
                continue
            # ★ 2026-11-08 改 mint_vals：check_mints 是「校验刻印名」，
            #   原来走 lookup_mintmark → 「九天攻」「圣战体」这类简称
            #   直接判成「查不到」，seer_build 的刻印校验就误报。
            info = self.mint_vals(s)
            if info and info.get("vals"):
                ok.append({"input": s, "name": info.get("name") or s, "vals": info["vals"]})
            else:
                bad.append(s)
        hints: list[str] = []
        if bad:
            # 给几个相近候选，方便 LLM 自我纠正
            for b in bad[:3]:
                try:
                    cands = self.mintmark_search(b, limit=3)
                    names = [c.get("name") for c in cands if c.get("name")]
                    if names:
                        hints.append(f"「{b}」查不到，相近的有：{'、'.join(names)}")
                except Exception:
                    pass
        return {"ok": ok, "bad": bad, "hints": hints}


    # ── 刻印系列 / 方向推断 ──────────────────────────────────────
    # 群友常只说系列名（「双威临一龙子」），具体哪一条要按上下文推：
    #   · 已有刻印的数值方向（威临=防65特防65 → 盾）
    #   · 学习力分配（防253 特防252 → 双防向）
    # 推出来的必须标注「这是推理的」，不能冒充用户原话。

    _DIR_CN = {"atk": "物攻", "sp_atk": "特攻", "hp": "体力",
               "def": "物防", "sp_def": "特防", "spd": "速度",
               "dual_atk": "双攻", "mixed": "混合"}


    def mint_class(self, mint_name: str) -> str:
        """查刻印属于哪个系列（如「赤洲龙子系列」「铠甲勇士系列」）。查不到返回 ""。

        ★ 关联路径（一开始只看 mintmark 表，完全漏了这张）：
            mintmark.id
              → universal_mintmark_part.mintmark_id
              → universal_mintmark_part.mintmark_class_id
              → mintmark_class.name
        覆盖：3834 条里 946 条（25%）。剩下的是 type_id=0/1 的老式刻印，
        它们在 ability_/skill_mintmark_part 表里，那两张**没有 class 字段**，真的查不到。
        """
        s = str(mint_name or "").strip()
        if not s:
            return ""
        try:
            rows = self._q(
                "select c.name from mintmark m "
                "join universal_mintmark_part p on p.mintmark_id = m.id "
                "left join mintmark_class c on c.id = p.mintmark_class_id "
                "where m.name = ? and c.name is not null limit 1", (s,)
            )
            return str(rows[0][0]) if rows else ""
        except Exception:
            return ""


    def mint_series_members(self, mint_name: str) -> list[str]:
        """列出与给定刻印**同一系列**的全部刻印名（去重）。

        比按名字前缀猜靠得住：刑天·威临 和 刑天·破岳 名字前缀相同，
        但帝皇·无极 同属铠甲勇士系列却没有共同前缀。
        """
        cls = self.mint_class(mint_name)
        if not cls:
            return []
        try:
            rows = self._q(
                "select distinct m.name from mintmark m "
                "join universal_mintmark_part p on p.mintmark_id = m.id "
                "join mintmark_class c on c.id = p.mintmark_class_id "
                "where c.name = ? order by m.name", (cls,)
            )
            return [r[0] for r in rows]
        except Exception:
            return []


    # 方向词 → 内部方向键。**长的优先匹配**：不先判「特攻」就会把「特攻」吃成「攻」。
    # ★ "MAIN_ATK" = 主攻项（2026-11-08）：玩家写「九天攻」时说的是「主攻那一项」，
    #   不是「物攻那项」。九天/圣战这类系列里物攻版和特攻版是成对的
    #   （九曲之刃 攻63 / 九曲之光 特攻63），必须由精灵流派决定选哪只。
    _DIR_WORDS = (
        ("特攻", "sp_atk"), ("特防", "sp_def"), ("双防", "def"), ("体力", "hp"),
        ("攻", "MAIN_ATK"), ("防", "def"), ("体", "hp"), ("速", "spd"),
    )


    def parse_series_direction(self, text: str) -> tuple[str, str]:
        """把「九天攻 / 圣战体 / V8 特攻」拆成 (系列名, 方向键)。

        玩家口语常这么写：系列名 + 一个方向字。旧实现只认纯系列名（"九天"），
        带方向词就整条查不到。返回 ("","") 表示不是这种写法。
        """
        s = str(text or "").strip()
        if not s or "·" in s:
            return ("", "")
        for word, dkey in self._DIR_WORDS:
            if s.endswith(word) and len(s) > len(word):
                return (s[: -len(word)].strip(), dkey)
        return ("", "")


    def mint_series(self, series: str) -> list[dict]:
        """列出某个刻印系列的全部条目及满级数值。

        series 传「赤洲龙子」「黄金残影」「刑天」这类前缀（不含「·」后缀）。
        desc 原始格式是「防御3/38,特攻7/75」——属性名后面紧跟等级数字。
        """
        s = str(series or "").strip()
        if not s:
            return []
        # ⓪ 先当「系列名」认：MintMarkClass 里有 97 个正式系列
        #    （九天系列 / 巅峰圣战系列 / V8系列 / 赤洲龙子系列 …）
        #    旧实现只按刻印名前缀匹配，传系列名永远返回空。
        cid = None
        try:
            for cand in (s, s[:-2] if s.endswith("系列") else s + "系列"):
                hit = self._manual_q(
                    "mintmark", "select ID from MintMarkClass where ClassName=?", (cand,)
                )
                if hit:
                    cid = int(hit[0][0])
                    break
            if cid is None:
                bare = s[:-2] if s.endswith("系列") else s
                hit = self._manual_q(
                    "mintmark",
                    "select ID, ClassName from MintMarkClass where ClassName like ? limit 1",
                    (f"%{bare}%",),
                )
                if hit:
                    cid = int(hit[0][0])
        except Exception:  # noqa: BLE001
            cid = None
        if cid is not None:
            out = []
            for mid, des, maxattr in self._manual_q(
                "mintmark",
                "select ID, Des, MaxAttriValue from MintMark where MintmarkClass=? order by ID",
                (cid,),
            ):
                vals: dict[str, int] = {}
                try:
                    arr = ast.literal_eval(str(maxattr)) if maxattr else None
                    if isinstance(arr, (list, tuple)) and len(arr) >= 6:
                        vals = dict(zip(
                            ("atk", "def", "sp_atk", "sp_def", "spd", "hp"),
                            [int(x) for x in arr[:6]],
                        ))
                except (ValueError, SyntaxError):
                    pass
                out.append({"id": mid, "name": des, "vals": vals, "suffix": ""})
            return out

        rows = self._q(
            "select id, name, desc from mintmark where name like ? order by name",
            (s + "%",)
        )
        out = []
        import re as _re3
        _KEYMAP = {"攻击": "atk", "防御": "def", "特攻": "sp_atk",
                   "特防": "sp_def", "速度": "spd", "体力": "hp"}
        for mid, nm, desc in rows:
            vals = {}
            # desc 形如 "防御3/38,特攻7/75,..." —— 属性名后面**紧跟等级数字**，
            # partition("/") 会切出 "防御3"，必须先剥掉尾部数字再查表。
            for part in str(desc or "").split(","):
                if "/" not in part:
                    continue
                k, _, v = part.partition("/")
                k = _re3.sub(r"\d+$", "", k.strip())
                v = v.strip()
                key = _KEYMAP.get(k)
                if key and v.isdigit():
                    vals[key] = int(v)
            if vals:
                out.append({"id": mid, "name": nm, "vals": vals,
                            "suffix": nm.split("·")[-1] if "·" in nm else ""})
        return out


    def mint_direction(self, mint_name: str, series: str = "") -> dict:
        """判断一条刻印偏哪个方向。返回 {dir, score, vals, why}。

        ★ 单属性峰值法（2026-11-03 用户校正后定稿）：
          ① 体力 >= 120 → 直接体印（135 档那批，绝对高档）
          ② 否则取 max(攻, 特攻, min(防,特防), 速)，谁是峰值就是哪向
          ③ 攻与特攻差 <=10 且都 >0 → 双攻印

        ★ 为什么双防用 min 而不是合计：
          蒲牢 防38+特防38=76 合计不算低，但它是「两条都不高」的单边攻印；
          狴犴 防60+特防60 才是「两条都高」的真盾。用 min 能区分这两者。

        ★ 前三版为什么废弃：
          · 占自身总和：体力天然占大头 → 蒲牢被判体印
          · 系列内相对：刑天攻普遍低，威临攻30 成系列最高 → 误判物攻
          · 全库归一化：速度分母仅 45，蒲牢 37/45=82% 压过攻 75/95=79% → 误判速度
        """
        # ★ 2026-11-08 改 mint_vals：mint_direction 是「从刻印数值反推它偏哪一项」，
        #   传进来的可能是简称（「九天攻」「圣战体」），lookup_mintmark 认不出，
        #   就会返回 {} 让上层以为「这颗印没方向」。
        info = self.mint_vals(mint_name)
        vals = (info or {}).get("vals") or {}
        if not vals:
            return {}

        def _v(key):
            return int(vals.get(key) or 0)

        a, sa = _v("atk"), _v("sp_atk")
        d, sd = _v("def"), _v("sp_def")
        sp, h = _v("spd"), _v("hp")

        # ① 体力绝对高档
        if h >= 120:
            return {"dir": "hp", "score": h, "vals": vals,
                    "why": "体力 %d（≥120 属高档体印）" % h}

        # ③ 双攻印
        if a > 0 and sa > 0 and abs(a - sa) <= 10 and a >= 50:
            return {"dir": "dual_atk", "score": max(a, sa), "vals": vals,
                    "why": "攻%d 特攻%d 双高" % (a, sa)}

        # ② 单属性峰值
        peak = {
            "atk": a,
            "sp_atk": sa,
            "def": min(d, sd),      # 双防要求两边都不低
            "spd": sp,
        }
        best = max(peak, key=lambda k: peak[k])
        if peak[best] <= 0:
            return {"dir": "mixed", "score": 0, "vals": vals}
        return {"dir": best, "score": peak[best], "vals": vals,
                "why": "%s峰值 %d" % (self._DIR_CN.get(best, best), peak[best])}


    def infer_main_direction(self, mints: list[str], ev: str = "") -> str:
        """从「已给的刻印 + 学习力」推断这套配装的主方向。

        返回 atk / sp_atk / def / hp / spd，推不出返回 ""。
        """
        score = {"atk": 0.0, "sp_atk": 0.0, "def": 0.0, "hp": 0.0, "spd": 0.0}
        # ① 已刻印的方向（权重高，因为它们是用户明确给的）
        for mn in (mints or []):
            s = str(mn or "").strip()
            if not s or "·" not in s:
                continue
            d = self.mint_direction(s)
            if d.get("dir") in score:
                score[d["dir"]] += 3.0
        # ② 学习力
        evmap = {}
        for piece in str(ev or "").replace("，", ",").split(","):
            if "=" not in piece:
                continue
            k, _, v = piece.partition("=")
            k = k.strip()
            v = v.strip()
            alias = {"攻": "atk", "防": "def", "特攻": "sp_atk",
                     "特防": "sp_def", "速": "spd", "体": "hp"}
            k = alias.get(k, k)
            if v.isdigit() and int(v) > 0:
                evmap[k] = evmap.get(k, 0) + int(v)
        for k, v in evmap.items():
            if k == "def":
                score["def"] += v / 100.0 * 1.5   # 防御和特防都算到 def 方向
            elif k == "sp_def":
                score["def"] += v / 100.0 * 1.5
            elif k in score:
                score[k] += v / 100.0 * 1.5
        best = max(score, key=lambda k: score[k])
        return best if score[best] > 0 else ""


    # 不参与「属性最高」命名的基名（与 tools/mint_picker.py 的
    # EXCLUDE_FROM_ATTR_NAMING 保持一致，两边改动要同步）。
    # 「圣战之无限」是适配特殊精灵的双攻印，玩家直接叫「无限」，
    # 不该抢「圣战体」这个名字（三只体都是 113，不排除就会随机给它）。
    _EXCLUDE_FROM_ATTR_NAMING = ("圣战之无限", "圣战之究极")


    def _pick_series_entry(self, items: list[dict], dkey: str, style: str = "") -> dict:
        """从某系列的条目里按「方向」挑一条。

        dkey 取值：
          "MAIN_ATK" 主攻项  —— 按 style 落成 atk / sp_atk（成对系列必须这样选）
          "atk" / "sp_atk" / "hp" / "spd"   单项峰值
          "def"             双防合计（承/重那种「双防高、副属性不同」的写法）

        并列时（成对版：物攻版和特攻版数值完全相同）再按 style 选主攻项，
        否则「九天体」会随机给九霄之钟（物攻44）而不是九霄之灵（特攻44）。
        style 缺失时按物攻处理（旧行为），不会报错。
        """
        def score(it):
            v = it.get("vals") or {}
            if dkey == "def":
                return int(v.get("def") or 0) + int(v.get("sp_def") or 0)
            if dkey == "MAIN_ATK":
                return max(int(v.get("atk") or 0), int(v.get("sp_atk") or 0))
            return int(v.get(dkey) or 0)

        if not items:
            return {}
        # 排除不参与属性命名的基名（无限/究极），全被排除时退回全集
        def _base_of(nm: str) -> str:
            for mk in ("[Ⅰ]", "αS", "α"):
                nm = nm.replace(mk, "")
            return nm.strip()
        _filtered = [x for x in items
                     if _base_of(x.get("name") or "") not in self._EXCLUDE_FROM_ATTR_NAMING]
        if _filtered:
            items = _filtered

        top = max(score(x) for x in items)
        cands = [x for x in items if score(x) == top]

        def tie(it):
            v = it.get("vals") or {}
            a, sa = int(v.get("atk") or 0), int(v.get("sp_atk") or 0)
            if style == "special":
                return -sa
            if style == "physical":
                return -a
            # dual / 未判定：谁的双攻合计高取谁
            return -(a + sa)

        cands.sort(key=tie)
        return cands[0]


    def pick_style_by_stats(self, name: str) -> str:
        """按种族值判流派：dual / physical / special（判不出返回 ""）。

        ★ 用种族值，不要用 attack_orientation —— 后者看技能表，
          南霜技能偏物理会被判 physical，但她种族 攻70/特攻148 是特攻向，
          配装方向按种族值才对。
        """
        try:
            hits = self.find_pets(str(name or ""))
            if not hits:
                return ""
            st = self.pet_stats(hits[0][0]) or {}
            a = int(st.get("atk") or 0)
            sa = int(st.get("sp_atk") or 0)
            if not (a or sa):
                return ""
            if min(a, sa) > 0 and abs(a - sa) <= 10:
                return "dual"
            return "physical" if a >= sa else "special"
        except Exception:
            return ""


    def complete_mint_series(self, mints: list[str], ev: str = "", name: str = "",
                             style: str = "") -> dict:
        """把「只写了系列名 / 系列+方向」的刻印补全成具体条目。

        mints 里若出现「赤洲龙子」「九天攻」这种**不带 · 后缀**的项，
        说明群友只说了系列名或方向词。

        name 传精灵名时按**种族值**判流派，用于在「成对版」里选对那一版：
          九天攻 @特攻精灵 → 九曲之光（不是九曲之刃）
          九天体 @特攻精灵 → 九霄之灵（不是九霄之钟）
        name 留空则按老行为（并列时取物攻那版）。

        返回 {mints: [...], inferred: [(系列, 选中的条目, 依据)], direction, style}
        没有需要补的就返回 inferred=[]，mints 原样。
        """
        out = list(mints or [])
        inferred = []
        # 方向来源优先级：显式 style > 按精灵种族值判 > ""（成对版并列时随机取一侧）
        style = str(style or "").strip()
        if not style and name:
            style = self.pick_style_by_stats(name)
        _STYLE_CN = {"physical": "物攻", "special": "特攻", "dual": "双攻"}

        def _dkey_cn(dk: str) -> str:
            if dk == "MAIN_ATK":
                return _STYLE_CN.get(style, "主攻") + "项"
            return self._DIR_CN.get(dk, dk)

        # 先算方向（用「已经有后缀的刻印 + 学习力」）
        base = [m for m in out if m and "·" in m]
        direction = self.infer_main_direction(base, ev)
        for i, mn in enumerate(out):
            s = str(mn or "").strip()
            if not s or "·" in s:
                continue
            # ★「九天攻 / 圣战体」这种「系列 + 方向词」写法：方向由词面直接给定，
            #   优先于「按学习力/已有刻印推断」——玩家明说了方向就照玩家的。
            _bare, _dkey = self.parse_series_direction(s)
            if _dkey:
                _series = self.mint_series(_bare)
                if _series:
                    pick = self._pick_series_entry(_series, _dkey, style)
                    if pick:
                        out[i] = pick["name"]
                        inferred.append({
                            "series": _bare,
                            "picked": pick["name"],
                            "direction": _dkey,
                            "direction_cn": _dkey_cn(_dkey),
                            "style": style,
                            "reason": (f"按你写的「{s}」直接取的"
                                       f"（该系列{_dkey_cn(_dkey)}最高）"),
                        })
                        continue
            series = self.mint_series(s)
            if not series:
                continue
            if not direction:
                # 推不出方向就留原样，让上层去问
                continue
            # 按方向挑：同系列里该方向数值最高的（并列时按流派选成对版）
            pick = self._pick_series_entry(series, direction, style)
            if not pick:
                continue
            out[i] = pick["name"]
            inferred.append({
                "series": s,
                "picked": pick["name"],
                "direction": direction,
                "direction_cn": _dkey_cn(direction),
                "style": style,
                "reason": f"按「{_dkey_cn(direction)}向」推的",
            })
        return {"mints": out, "inferred": inferred, "direction": direction, "style": style}


    def pet_build(self, name_or_id) -> dict:
        """查精灵专属配装（pet_build 表）。查不到返回 {}。

        ★ 为什么需要：通用 PRESET_MINTS 只按「物攻/特攻」分两套，
          对无极圣武（二角极差）、无为觉者（三310）、玄武（双防向）全给错。
          实例：bot 算「顶配无极」默认套爆攻印「黄金残影·希望×2+修罗·寂灭」，
          要人提醒才改成「瓏·寅勇×2+星辉·相伴」。
        """
        try:
            pid = None
            if isinstance(name_or_id, int):
                pid = name_or_id
            else:
                hits = self.find_pets(str(name_or_id))
                if hits:
                    pid = hits[0][0]
            if not pid:
                return {}
            rows = self._kb.execute(
                "select pet_id, pet_name, mints, suit, title, eye, nature, ev, "
                "team_skip, soulmod, note from pet_build where pet_id = ?", (pid,)).fetchall()
            
            if not rows:
                return {}
            r = rows[0]
            return {
                "pet_id": r[0], "pet_name": r[1],
                "mints": [x.strip() for x in str(r[2] or "").split(",") if x.strip()],
                "suit": r[3] or "", "title": r[4] or "", "eye": r[5] or "",
                "nature": r[6] or "", "ev": r[7] or "",
                "team_skip": r[8] or "", "soulmod": r[9] or "",
                "note": r[10] or "",
            }
        except Exception:
            return {}


    def config_view(
        self,
        name: str,
        *,
        talent: int = 31,
        nature: str = "",
        ev: Any = 0,
        mints: list[str] | None = None,
        suit: str = "",
        title: str = "",
        eye: str = "",
        year_bonus: bool = True,
        team: bool = True,
        hpup: int = 20,
        level: int = 100,
        soulmod_pct: float = 0.0,
        team_skip: str = "",
        soulmod_atk_diff: int = 0,
        soulmod_average: bool = False,
        soulmod_double_def_pct: float = 0.0,
        # 魂印派生：None = 按这只精灵自己的魂印自动判断；
        # ""/"无" = 明确不算；其它字符串（"均分"/"双攻差5"/"体力20"/"双防15"）照解析。
        soulmod: str | None = None,
        gems: list[str] | None = None,
    ) -> dict[str, Any]:
        """组装配置图数据（字段对齐手册 app 的配置计算器导出图）。

        ★★ 改这个函数之前，先读工作区里的 `配置图与面板计算-交接说明.md`
           里面写了：最终公式（学习力/4 保留小数）、四种魂印派生、
           pet_build 专属配装表、以及四个真踩过的坑。
           公式已经错过四版，别再凭直觉改。

        返回结构：
          pet        名字/ID/属性/立绘 resource_id
          base       基础属性：等级/学习力合计/天赋/体力上限/性格/特性
          extra      额外数值：战队加成 / 额外加成（年费+10 走 year_bonus）
          battle     战斗属性：六项最终值 + 各项学习力
          equipment  套装/目镜/称号（名字 + 逐项加成）
          mintmarks  三个刻印（名字 + 图标 id）
          judgement  empty_hint / warn
        """
        view: dict = {
            "found": False, "pet": {}, "base": {}, "extra": {},
            "battle": [], "equipment": {}, "mintmarks": [],
            "empty_hint": None, "warn": [],
        }
        hits = self.find_pets(name) if hasattr(self, "find_pets") else []
        if not hits:
            view["empty_hint"] = f"找不到精灵：{name}"
            return view
        pid, petname = hits[0]
        stats = self.pet_stats(pid) or {}
        if not stats:
            view["empty_hint"] = f"{petname} 没有种族值数据"
            return view

        # ① 精灵基本信息
        # ★ 2026-11-04 修复：原来调 self.type_name_of()，但该方法从未存在；
        #   因为外面套了 hasattr 守卫，不报错但 types 恒为空 →
        #   配置图卡片上属性栏一直是空白。改用实际存在的 pet_type()。
        type_name = ""
        res_id = None
        try:
            row = self._q("select type_id, resource_id from pet where id=?", (pid,))
            if row:
                res_id = row[0][1]
            type_name = self.pet_type(pid) or ""
        except Exception:
            pass
        # ★ 2026-11-16：性格没指定时按流派选一个**游戏里真实存在**的，
        #   并且要真的参与计算（不只是图上写个字）。
        #   游戏 25 种性格（nature id 0~24）里没有「什么都不加」的那一种，
        #   所以留空时必须自己挑一个，不能显示一个虚构名字。
        if not str(nature or "").strip():
            nature = self._default_nature(petname)
        # 默认三件套 —— 统一走 _resolve_equip（别在这里再写一遍规则）
        suit, title, eye = self._resolve_equip(suit, title, eye)
        view["found"] = True
        view["pet"] = {
            "name": petname, "id": pid, "types": type_name,
            "resource_id": res_id,
        }

        # ② 学习力
        alias = {"攻": "atk", "防": "def", "特攻": "sp_atk", "特防": "sp_def",
                 "速": "spd", "体": "hp", "hp": "hp", "atk": "atk", "def": "def",
                 "sp_atk": "sp_atk", "sp_def": "sp_def", "spd": "spd"}
        ev_by_key: dict[str, int] = {}
        ev_all = 0
        if isinstance(ev, str) and "=" in ev:
            for piece in str(ev).replace("，", ",").split(","):
                piece = piece.strip()
                if not piece or "=" not in piece:
                    continue
                kk, vv = piece.split("=", 1)
                key = alias.get(kk.strip())
                if key and vv.strip().lstrip("-").isdigit():
                    ev_by_key[key] = int(vv)
        else:
            try:
                ev_all = int(ev or 0)
            except (TypeError, ValueError):
                ev_all = 0
        ev_total = sum(ev_by_key.values()) if ev_by_key else ev_all * len(_STAT_KEYS)

        # ③ 基础属性区
        view["base"] = {
            "level": level,
            "ev_total": ev_total,
            "talent": talent,
            "hpup": f"{min(int(hpup or 0), 20)}/20",
            "nature": str(nature),
            "ability": "（默认不选）",
        }

        # ④ 额外数值区：战队 +10/+15 + 年费全属性+10
        team_vals = dict(self._TEAM_MAX) if team else {}
        # 战队极差向：允许跳过某项（如「跳特攻」= 特攻不点）
        # ★ 2026-11-25 鱼片：默认也按种族推断 —— 跟 build_view / seer_build 统一。
        #   不统一的时候同一只精灵两条路径差 15（非本攻那点战队加成一边加一边不加）。
        _ts = str(team_skip or "").strip() or self.suggest_team_skip(name)
        _skip = {s.strip() for s in _ts.replace("，", ",").split(",") if s.strip()}
        _skip_keys = set()
        for _s in _skip:
            _k = self._CN2KEY.get(_s, _s)
            if _k in team_vals:
                _skip_keys.add(_k)
        for _k in _skip_keys:
            team_vals.pop(_k, None)
        year_vals = {k: 10 for k in _STAT_KEYS} if year_bonus else {}
        view["extra"] = {
            "team": [{"key": k, "cn": self._STAT_CN.get(k, k),
                      "now": team_vals.get(k, 0), "max": self._TEAM_MAX.get(k, 0)}
                     for k in _STAT_KEYS],
            "year_bonus": bool(year_bonus),
            "year_vals": [{"key": k, "cn": self._STAT_CN.get(k, k), "val": 10}
                          for k in (_STAT_KEYS if year_bonus else [])],
            "team_total": sum(team_vals.values()),
            "year_total": sum(year_vals.values()),
        }

        # ⑤ 装备区
        def _pack(label: str, nm: str, lookup):
            if not nm:
                return {"label": label, "name": "", "vals": [], "text": ""}
            info = {}
            try:
                info = lookup(nm) or {}
            except Exception:
                info = {}
            vals = info.get("vals") or {}
            items = [{"key": k, "cn": self._STAT_CN.get(k, k), "val": int(vals.get(k, 0) or 0)}
                     for k in _STAT_KEYS if int(vals.get(k, 0) or 0)]
            if not items and info.get("text"):
                view["warn"].append(f"{label}「{nm}」只有文案、没有逐项数值")
            return {"label": label, "name": nm, "vals": items,
                    "id": info.get("id"),
                    "text": str(info.get("text") or "")[:120]}

        view["equipment"] = {
            "suit": _pack("套装", suit, getattr(self, "lookup_suit", lambda x: {})),
            "eye": _pack("目镜", eye, getattr(self, "lookup_eyepiece", lambda x: {})),
            "title": _pack("称号", title, getattr(self, "lookup_title", lambda x: {})),
        }

        # ⑥ 刻印
        mm_list = []
        # ★ 2026-11-08 改 mint_vals（+按精灵流派分流）：
        #   原来走 lookup_mintmark，它认不出「九天攻」「圣战体」这类
        #   「系列+方向」简称，配置图会直接报「刻印查不到」。
        #   而且必须传 style —— 不传就固定给物攻版，
        #   特攻精灵拿到的刻印加成是错的项（攻41 而不是特攻41）。
        _cfg_style = ""
        try:
            _cfg_style = self.pick_style_by_stats(petname)
        except Exception:  # noqa: BLE001
            _cfg_style = ""
        for mn in (mints or [])[:3]:
            info = self.mint_vals(mn, style=_cfg_style)
            _vals = info.get("vals") or {}
            mm_list.append({
                "name": str(info.get("name") or mn),
                "id": info.get("id"),
                "vals": _vals,
                # 逐项（只列非零），模板直接渲染
                "vals_list": [{"key": k, "cn": self._STAT_CN.get(k, k), "val": int(_vals.get(k, 0) or 0)}
                              for k in _STAT_KEYS if int(_vals.get(k, 0) or 0)],
                # 2026-11-16：固定六格（攻/防/特攻/特防/速/体），缺的为 0。
                #   vals_list 只列非零，三颗刻印条目数不同 → 排出来参差不齐；
                #   用这个固定顺序渲染，三颗的每一项上下一定对齐，好横向比大小。
                "vals_six": [{"key": k, "cn": self._STAT_CN.get(k, k),
                              "val": int(_vals.get(k, 0) or 0)} for k in _STAT_KEYS],
                "found": bool(info),
            })
            if not info:
                view["warn"].append(f"刻印「{mn}」查不到")
        # ⑥.5 刻印绑定的宝石（每个刻印最多一颗）
        #     gems 参数写法：["威力宝石Lv7@星纪", "攻击+1宝石Lv8", "威力宝石Lv6@折服"]
        #     第一段是宝石全名/简称，@ 后面是绑定的技能名
        #     ★必须在刻印对称重排之前算好，并和刻印一起重排，否则宝石会错位
        _gems = []
        for _spec in (gems or [])[:3]:
            _s = str(_spec or "").strip()
            if not _s:
                _gems.append(None)
                continue
            _gname, _, _skill = _s.partition("@")
            _gname = _gname.strip()
            _info = self.lookup_gem(_gname) if hasattr(self, "lookup_gem") else {}
            _lvl = int(_info.get("level") or 0)
            # ★ 2026-11-18：校验 @ 后面的技能是不是这只精灵的。
            #   bot 实测「gem1=威力宝石Lv8@九曲之光」（刻印名）和
            #   「gem1=威力宝石Lv8@丧月之夜」（谱尼没这技能）都静默通过，
            #   图上就画成「绑定技能 → 九曲之光」这种错的东西。
            _sk = _skill.strip()
            if _sk:
                try:
                    _own = self._q(
                        "select count(*) from skill s "
                        "join skillinpetorm l on l.skill_id = s.id "
                        "join pet p on p.id = l.pet_id "
                        "where p.id = (select id from pet where name=? limit 1) "
                        "and s.name = ?", (petname, _sk))
                    _own_n = int(_own[0][0]) if _own else 0
                    if _own_n == 0:
                        _exists = self._q(
                            "select count(*) from skill where name=?", (_sk,))
                        _ex_n = int(_exists[0][0]) if _exists else 0
                        if _ex_n == 0:
                            view["warn"].append(
                                f"宝石绑定「{_sk}」：技能库里没有这个名字"
                                f"（@ 后面要填技能名，不是刻印名）")
                        else:
                            view["warn"].append(
                                f"宝石绑定「{_sk}」不是{petname}的技能，"
                                f"图上仍会显示但这只精灵用不到")
                except Exception:  # noqa: BLE001
                    pass

            _gems.append({
                "raw": _s,
                "id": _info.get("id"),
                "name": _info.get("name") or _gname,
                "effect": _info.get("desc") or "",
                "skill": _sk,
                # 2026-11-16：图上要画「菱形 + 等级罗马数字」，等级从名字里拿不到
                #   （「威力宝石Lv7」这种能，但「护罩回溯宝石V」用的是罗马数字），
                #   所以直接用库里的 level 字段。
                "level": _lvl,
                "roman": {1: "I", 2: "II", 3: "III", 4: "IV", 5: "V",
                          6: "VI", 7: "VII", 8: "VIII", 9: "IX", 10: "X"}.get(_lvl, str(_lvl)),
                "found": bool(_info),
            })
        view["gems"] = _gems
        # ★ 同名刻印摆两边（对齐手册配置图：A / B / A）
        #   三个刻印里若有两个同名，把它们分到首位和末位，中间放另一个。
        if len(mm_list) == 3:
            # 宝石跟着刻印走：先配对，再一起重排
            for _i, _m in enumerate(mm_list):
                _m["gem"] = _gems[_i] if _i < len(_gems) else None
            names = [m.get("name") or "" for m in mm_list]
            if names[0] == names[1] and names[0] != names[2]:
                mm_list = [mm_list[0], mm_list[2], mm_list[1]]
            elif names[1] == names[2] and names[0] != names[1]:
                mm_list = [mm_list[1], mm_list[0], mm_list[2]]
            elif names[0] == names[2]:
                pass          # 已经对称
            else:
                # 有两个同名但位置不规整，按次数重排成 A/B/A
                from collections import Counter as _Counter
                _cnt = _Counter(names)
                _dup = [n for n, c in _cnt.items() if c >= 2]
                if _dup:
                    _d = _dup[0]
                    _other = [m for m in mm_list if (m.get("name") or "") != _d]
                    _same = [m for m in mm_list if (m.get("name") or "") == _d]
                    if _other and len(_same) >= 2:
                        mm_list = [_same[0], _other[0], _same[1]]
        view["mintmarks"] = mm_list


        # ⑦ 战斗属性：六项最终值 + 各项学习力
        #    stat_view 只算「种族+学习力+刻印+套装/称号/目镜」，
        #    战队加成和年费（全属性+10）是额外两段，要在这里补。
        # ★ stat_view 现在自己也会加战队/年费，这里必须传 False 关掉，
        #   否则同一份加成会被算两遍。
        st = self.stat_view(
            petname, talent=talent, nature=nature, ev=ev,
            mints=list(mints or []), suit=suit, title=title, eye=eye,
            team=False, year_bonus=False, hpup=0,
            # ★ 2026-11-17：魂印派生由**本函数**在下面应用，
            #   这里必须传 "" 关掉，否则 stat_view 算一遍、这里再算一遍。
            soulmod="",
        )
        battle = []
        _extra_flat = dict(team_vals) if team else {}
        if year_bonus:
            for _k in _STAT_KEYS:
                _extra_flat[_k] = _extra_flat.get(_k, 0) + 10
        # 体力上限药剂：只加体力，最多 20（permanent）
        _hpup = min(int(hpup or 0), 20)
        if _hpup:
            _extra_flat["hp"] = _extra_flat.get("hp", 0) + _hpup
        for r in (st.get("rows") or []):
            ev_v = ev_by_key.get(r["key"], 0) if ev_by_key else ev_all
            _flat = int(_extra_flat.get(r["key"], 0))
            battle.append({
                "key": r["key"], "cn": r["cn"],
                "value": int(r["final"]) + _flat,
                "ev": ev_v,
                "base": r["base"], "mint": r["mint"],
                "overlay": r["overlay"], "flat": _flat,
            })
        # ⑧ 魂印派生（体力换属性 / 英雄之耀 / 总和均分 / 双防转化）
        #    ★ 算法本体在 _apply_soulmod —— 2026-11-17 十号鱼：
        #      原来这 70 多行写死在 config_view 里，stat_view 没有对应实现，
        #      同一只精灵两个入口差到 3868。现在两边都只调这一个方法（坑 25）。
        _sm_res = self.resolve_soulmod(
            pid, soulmod,
            soulmod_pct=soulmod_pct, soulmod_atk_diff=soulmod_atk_diff,
            soulmod_average=soulmod_average,
            soulmod_double_def_pct=soulmod_double_def_pct,
        )
        view["soulmod"] = _sm_res
        _sm_notes = self._apply_soulmod(battle, _sm_res)
        if _sm_notes:
            view.setdefault("notes", []).extend(_sm_notes)
        if _extra_flat:
            view.setdefault("notes", []).insert(0,
                "已叠加：战队加成" + ("＋年费全属性+10" if year_bonus else "") + ("＋体力上限药剂+%d" % _hpup if _hpup else ""))
        view["battle"] = battle
        view["total"] = st.get("total")
        if st.get("missing_mints"):
            view["warn"].append("未找到刻印：" + "、".join(st["missing_mints"]))
        # 六项和按最终「战内面板」算（含战队/年费/药剂/魂印派生）
        if battle:
            view["total"] = sum(b["value"] for b in battle)
        return view


    # 手册 MintMark.Type → 人话（2026-11-09）
    #   ★ 值里不要带括号 —— 输出时外面会套一层「（…）」，否则变括号套括号。
    #   ★ 实测过每类的实际内容，别照名字猜：
    #     Type=0  386 条  微型攻击刻印 / 王者级体力刻印 / 高级全能刻印
    #                      → 老版「能力刻印」，不用升级就有数值，MaxAttriValue 是空的
    #     Type=1  660 条  撞击刻印（先制+1）/ 电光火石刻印（威力+15）
    #                      → 「技能刻印」，EffectDes 写明给哪个技能加什么
    #     Type=3 2788 条  睿智 / 狂战 / 焚世之炎
    #                      → 现行「全能刻印」，有 MaxAttriValue，才谈几角
    #     Type=4    3 条  小碎片 / 中碎片 / 大碎片
    #                      → 「刻印碎片」（合成材料），六项全空、连 EffectDes 都没有
    _MINT_KIND = {
        0: "老版能力刻印，非全能",
        1: "技能刻印",
        3: "全能刻印",
        4: "刻印碎片",
    }


    def mint_vals(self, mint_name: str, style: str = "") -> dict[str, Any]:
        """刻印名 / 简称 → {name, id, vals}（格式与 lookup_mintmark 一致）。

        ★ 2026-11-08 加（bot 自测报的 bug）：
          `lookup_mintmark` **认不出「系列+方向」简称** ——
          `lookup_mintmark("九天攻")` 返回空（它的模糊匹配要求名字里含「九天攻」，
          但真正的名字是「九曲之刃」）。而 `seer_mintmark` 走的是
          `mintmark_manual_search`（它会拆系列+方向），所以同一个简称
          两个工具结果不一致：mintmark 认得、stat 认定「未找到」。

        ★★ 第二次修：加 `style`。
          `mintmark_manual_search` 默认给物攻版，**调用方得告诉它精灵是什么流派**。
          bot 实测「空元行者(special) 和伏尔格安(physical) 都出圣战之渊α(攻41)，
          特攻精灵白给」—— 就是这里没传 style。
          调用方（stat_view / build_view / config_view）应按精灵传
          `pick_style_by_stats(petname)`。
        """
        info = self.lookup_mintmark(mint_name) or {}
        if info.get("vals"):
            return info
        try:
            rows = self.mintmark_manual_search(mint_name, 1, style=style)
        except Exception:  # noqa: BLE001
            rows = []
        if not rows:
            return info or {}
        r = rows[0]
        mx = list(r.get("max") or [])
        ex = list(r.get("extra") or [])
        keys = ("atk", "def", "sp_atk", "sp_def", "spd", "hp")

        # ★ 2026-11-18：补 ID。
        #   原来这里写死 "id": None，因为 _mint_query_chain 的 SQL 没 SELECT ID。
        #   后果：配置图靠 mm["id"] 找图标 → 变成 None.png → 图标永远不显示
        #   （鱼片实测「九天刻印图标没有」就是这个）。
        #   这里用名字反查一次，不动那 293 行查询链。
        _mid = None
        try:
            _nm = str(r.get("name") or "").strip()
            if _nm:
                _hit = self._manual_q(
                    "mintmark",
                    "select ID from MintMark where Des=? limit 1", (_nm,))
                if _hit:
                    _mid = int(_hit[0][0])
        except Exception:  # noqa: BLE001
            _mid = None

        return {
            "name": r.get("name"),
            "id": _mid,
            "source": "manual_search",
            "vals": {k: (int(mx[i]) if i < len(mx) else 0) for i, k in enumerate(keys)},
            "extra": {k: (int(ex[i]) if i < len(ex) else 0) for i, k in enumerate(keys)},
        }


    def stat_view(
        self,
        name: str,
        *,
        talent: int = 31,
        nature: str = "",
        ev: Any = 0,
        mints: list[str] | None = None,
        suit: str = "",
        title: str = "",
        eye: str = "",
        team: bool = True,
        year_bonus: bool = True,
        team_skip: str = "",
        # ★ 2026-11-16：原来是 0，而 config_view 是 20 —— 同一个参数两个默认值，
        #   导致「六项和均分」型精灵（无为觉者）stat 比配置图每项少 10。
        #   统一成 20（满配默认带体力上限药剂）。要裸算传 hpup=0。
        hpup: int = 20,
        # ★ 2026-11-17：魂印派生。**默认 None = 按这只精灵自己的魂印自动算**，
        #   和配置图同一个口径（都走 resolve_soulmod）。
        #   要裸面板传 soulmod="" 或 "无"；要试算别的类型传 "均分" / "双攻差5" / ...
        soulmod: str | None = None,
        soulmod_pct: float = 0.0,
        soulmod_atk_diff: int = 0,
        soulmod_average: bool = False,
        soulmod_double_def_pct: float = 0.0,
    ) -> dict[str, Any]:
        """面板计算：种族值 → 满级面板（可叠刻印/套装/称号/目镜）。

        ev 两种写法：
          单个整数            → 六项都刷这么多（一般用 0 或 255）
          "atk=254,hp=148"    → 分项，未指定的项按 0

        返回 rows 每项含 base / ev / mult / value / extra / final，
        judgement 字段：empty_hint / overlay_hint
        """
        view: dict = {
            "found": False, "name": name, "pid": None,
            "rows": [], "empty_hint": None, "overlay_hint": None,
            "mint_names": [], "suit": suit, "title": title, "eye": eye,
        }
        hits = self.find_pets(name) if hasattr(self, "find_pets") else []
        if not hits:
            view["empty_hint"] = f"找不到精灵：{name}"
            return view
        pid, petname = hits[0]
        stats = self.pet_stats(pid) or {}
        if not stats:
            view["empty_hint"] = f"{petname} 没有种族值数据"
            return view
        view["found"] = True
        view["name"] = petname
        view["pid"] = pid

        # ★ 2026-11-16：默认三件套和 config_view 走同一个方法，
        #   否则 stat 少算 370（晨曦120+神话150+AH100）。
        suit, title, eye = self._resolve_equip(suit, title, eye)

        # ① 学习力写法
        alias = {"攻": "atk", "防": "def", "特攻": "sp_atk", "特防": "sp_def",
                 "速": "spd", "体": "hp", "hp": "hp", "atk": "atk", "def": "def",
                 "sp_atk": "sp_atk", "sp_def": "sp_def", "spd": "spd"}
        ev_by_key: dict[str, int] = {}
        ev_all = 0
        if isinstance(ev, str) and "=" in ev:
            for piece in str(ev).replace("，", ",").split(","):
                piece = piece.strip()
                if not piece or "=" not in piece:
                    continue
                kk, vv = piece.split("=", 1)
                key = alias.get(kk.strip())
                if key and vv.strip().lstrip("-").isdigit():
                    ev_by_key[key] = int(vv)
        else:
            try:
                ev_all = int(ev or 0)
            except (TypeError, ValueError):
                ev_all = 0

        # ② 刻印叠加
        extra = {k: 0 for k in _STAT_KEYS}
        mint_used: list[str] = []
        for mn in (mints or [])[:3]:
            # ★ 2026-11-08 改 mint_vals：lookup_mintmark 认不出「九天攻」「圣战体」
            #   这类「系列+方向」简称，而 seer_mintmark 认得 —— bot 自测发现
            #   同一个简称在 seer_stat 里报「未找到」，在 seer_mintmark 里正常。
            # ★ 并且要传 style：不传就固定给物攻版，
            #   bot 实测「空元行者(特攻向)也出圣战之渊α(攻41)」。
            info = self.mint_vals(mn, style=self.pick_style_by_stats(petname))
            if not (info and info.get("vals")):
                view.setdefault("missing_mints", []).append(mn)
                continue
            mint_used.append(str(info.get("name") or mn))
            for k, v in (info.get("vals") or {}).items():
                if k in extra:
                    extra[k] += int(v or 0)
        view["mint_names"] = mint_used

        # ③ 套装 / 称号 / 目镜（走已有的加成表；查不到就跳过）
        ov: dict[str, int] = {k: 0 for k in _STAT_KEYS}
        hints: list[str] = []
        for kind, label, fn in ((suit, "套装", self.lookup_suit),
                                (eye, "目镜", self.lookup_eyepiece),
                                (title, "称号", self.lookup_title)):
            if not kind:
                continue
            try:
                info = fn(kind) or {}
            except Exception:
                info = {}
            bonus = info.get("vals") or {}
            if bonus:
                for k, v in bonus.items():
                    if k in ov:
                        ov[k] += int(v or 0)
                hints.append(f"{label}「{info.get('name') or kind}」已计入")
            elif info.get("text"):
                hints.append(f"{label}「{kind}」只有文案、没有逐项数值")
            else:
                hints.append(f"{label}「{kind}」查不到")
        if hints:
            view["overlay_hint"] = "；".join(hints)

        # ③.5 战队加成 + 年费（额外两段，直接加，不参与性格修正）
        #   ★ 2026-11-04 修复：team 参数此前只是声明、函数体里从没使用，
        #     导致 stat_view 这条路径（seer.py stat / build）永远少算
        #     战队(攻15 防15 特攻15 特防15 体30 速10) + 年费(全属性+10)。
        #     柯尔霍德晨曦顶配因此显示 649，实际应为 704。
        #   额外加成不吃性格修正，所以放在 _stat_value 之后做加法。
        flat: dict[str, int] = {}
        if team:
            flat = dict(self._TEAM_MAX)
            # ★ 2026-11-25 鱼片：默认按种族推断要跳哪一项 ——
            #   build_view / config_view / seer_build 全部走同一条规则，
            #   否则同一只精灵的六项和会因为「非本攻那 15 点加不加」差一档。
            _ts = str(team_skip or "").strip() or self.suggest_team_skip(name)
            _skip = {
                s.strip()
                for s in _ts.replace("，", ",").split(",")
                if s.strip()
            }
            for _s in _skip:
                _k = self._CN2KEY.get(_s, _s)
                if _k in flat:
                    flat.pop(_k, None)
        if year_bonus:
            for _k in _STAT_KEYS:
                flat[_k] = flat.get(_k, 0) + 10
        # 体力上限药剂：只加体力，单只最多 +20（永久）
        _hpup = min(int(hpup or 0), 20)
        if _hpup:
            flat["hp"] = flat.get("hp", 0) + _hpup
        view["team"] = bool(team)
        view["year_bonus"] = bool(year_bonus)
        view["flat"] = dict(flat)
        view["flat_total"] = sum(flat.values())

        # ④ 逐项算
        rows = []
        for key in _STAT_KEYS:
            base = stats.get(key)
            if base is None:
                base = stats.get(key.replace("sp_", "sp"))
            if base is None:
                continue
            base = int(base)
            mult = 1.0 if key == "hp" else self._nature_mult(nature, key)
            ev_key = ev_by_key.get(key, 0) if ev_by_key else ev_all
            val = self._stat_value(base, talent, ev_key, mult, key == "hp")
            final = val + extra.get(key, 0) + ov.get(key, 0) + flat.get(key, 0)
            rows.append({
                "key": key, "cn": self._STAT_CN.get(key, key),
                "base": base, "ev": ev_key, "mult": mult,
                "value": val, "mint": extra.get(key, 0),
                "overlay": ov.get(key, 0), "flat": flat.get(key, 0),
                "final": final,
            })
        # ④ 魂印派生（和 config_view 同一份实现）
        _sm_res = self.resolve_soulmod(
            pid, soulmod,
            soulmod_pct=soulmod_pct, soulmod_atk_diff=soulmod_atk_diff,
            soulmod_average=soulmod_average,
            soulmod_double_def_pct=soulmod_double_def_pct,
        )
        view["soulmod"] = _sm_res
        _bt = [{"key": r["key"], "value": r["final"]} for r in rows]
        _sm_notes = self._apply_soulmod(_bt, _sm_res)
        if _sm_notes:
            for r, b in zip(rows, _bt):
                if b["value"] != r["final"]:
                    r["soulmod"] = b["value"] - r["final"]
                r["final"] = b["value"]
            view["soulmod_notes"] = _sm_notes
        view["rows"] = rows
        view["total"] = sum(r["final"] for r in rows)
        return view


