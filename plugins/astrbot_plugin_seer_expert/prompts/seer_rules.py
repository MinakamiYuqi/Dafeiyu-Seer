# -*- coding: utf-8 -*-
"""赛尔号专家插件：数据源纪律、意图微卡、规则/算例分离与数据化触发规则。"""
from __future__ import annotations

import logging
import re
from typing import Any

from .session_state import classify_intent, wants_examples

logger = logging.getLogger("astrbot_plugin_seer_expert.prompts")

POOL_KEYWORDS = ("限二", "限三", "限零", "限2", "限3", "禁用池", "池子", "专家池", "点池")

# ════════════════════════════════════════════════════════════════════════
# 精简稳定底座 + 按意图加载的 4 张微卡（替代原先每轮必塞的 1360 字巨型底座）
# ════════════════════════════════════════════════════════════════════════

MINIMAL_CORE_TEXT = (
    "【数据源纪律·赛尔号】本条涉及赛尔号，事实必须来自本地 SeerAPI / 规则库工具："
    "严禁调用联网搜索，严禁凭记忆编造数值、机制、倍率或判定顺序。"
    "玩家只给基础名（如尤纳斯/索伦森/谱尼）时默认讲种族值最高的进化形态。"
    "工具返回「未收录」或资料不全时直接说明并留给玩家补充，宁可少说绝不胡编。"
)

DAMAGE_CARD_TEXT = (
    "【伤害口径】属性克制倍率与伤害数值一律以 seer_type_chart / seer_damage 返回为准，禁止脑算。"
    "默认对手三项抗性满 35%（暴击/固伤/粉伤），不传抗性参数即按满抗算；多段固伤/粉伤逐段过抗再相加（1 点过 35% 仍打 1 点），回答写明「按对手满抗性」。"
    "算百分比/固伤必须用玩家给的实际体力 H，没给先问，禁止套用 1100/238/137/163 等旧算例。"
    "四条通道过一遍：红伤 / 固伤 / 粉伤 / 真伤 + 每回合持续；增减伤不抵扣，总减伤 = 1-(1-通用)×(1-额外)，晨曦归减伤侧。"
)

BUILD_CARD_TEXT = (
    "【配招与配置口径】给配招建议默认按「先手 / 强化 / 免控 / 150大招 / 第五技能」五格排，"
    "先查 seer_moveset 对号；空元等有既定流派的按流派摆位走。"
    "配置图分清两类：问「怎么配/抄作业/有没有配置图」先查群友投稿 seer_player_config；"
    "明确要「生成/算一张/按刻印算」才调 seer_config_card 现算。"
)

PVP_CARD_TEXT = (
    "【游戏内实时查询·两个工具绝不合并】问巅峰战绩/段位/胜率/打了几场 → 只调 seer_pvp；"
    "问阵容/出战/待命/带了哪几只 → 只调 seer_roster。"
    "分开问就分开答，禁止一次全调或拼在同一条回复里。"
)

LOOKUP_CARD_TEXT = (
    "【词条与判定口径】问「吸血/减伤/护盾/致命一击/烧伤」等通用效果先调 seer_glossary；专属效果用 seer_effect。"
    "遇到「未触发/触发/回合数/取整」等判定词先调 seer_rules(keyword=…) 看玩家确认定义，不要没搜就说「库里没定义」。"
)

# 保留常量名兼容旧引用
CORE_DISCIPLINE_TEXT = MINIMAL_CORE_TEXT

CONFIG_GEN_TEXT = (
    "【配置：他要你算】群友话里有「生成/算/画/按刻印」这类字眼 → 他要的是"
    "**你现算的数值图**，直接调 seer_config_card 生成；不用先发群友投稿截图。"
)

CONFIG_UPLOAD_FIRST_TEXT = (
    "【配置：先看投稿】群友只是问「怎么配 / 有没有配置图 / 抄作业」→ "
    "**先调 seer_player_config**。它回「有 N 套投稿」时，**必须把清单转述给群友、"
    "等他说「看第 N 套」再发图；这一次回答里不要自己再算一张**。"
    "只有它回「没有投稿」时才自己算。（投稿是别人实拍截图，config_card 是按刻印现算的，别混着说。）"
)

CROWN_MINT_TABLE = (
    "【刻印·冠名类别名】「XX冠名」是**完整的一个刻印别名**，**别拆**。对照表：\n"
    "  火王冠名=焚世之炎　水王冠名=沧海之笙　冰王冠名=寂杀之凌\n"
    "  飞王冠名=拥风之羽　混飞冠名=黯辰之羽　草王冠名=繁馨之芳\n"
    "  混地冠名=无间之岳　魂地冠名=悼亡之岳　邪灵王冠名=冥妖之寂\n"
    "  秘战冠名=源生之契　古龙冠名=龙荒之息　暗冰冠名=寒渊之月\n"
    "  火电冠名=灼雷之迅　圣逼冠名=圣耀之霆　暴逼冠名=轰天之霆\n"
    "  普王冠名=不败之冕　次王冠名=源星之埃　混暗冠名=永噤之夜\n"
    "查的时候 keyword 传整词（如 keyword=\"火王冠名\"），整词查不到再说查不到，别拆词重试。"
)

COLD_KING_COMBO_TEXT = (
    "【冰王（外号 48）的「强化接先手」是连击技·必须按连击公式】\n"
    "先手＝**凝寒止喧 #37809**：威力 **1**、物理、冰系、先制+3，"
    "**连续攻击 90 次**，**自身处于真实能力提升状态时效果翻倍 → 180 次**。\n"
    "强化＝**傲视千川 #26781**：全属性 **+1**（对手冰封时翻倍→+2）、"
    "下 2 回合攻击伤害 **额外 +100%**（独立乘区 ×2）、下 2 回合全技能先制+2。\n"
    "「傲视接先手」= 攻击先按等级换算 → 进 base（威力用 **1**）"
    "→ ×本系1.5 → ×克制 → ×浮动 → ×**180 连击** → ×通用增伤（强能等）→ ×傲视 **×2**。\n"
    "易错点：① 90 是次数不是威力 ② 漏翻倍用 90 ③ 漏按攻击等级换算 ④ 傲视 100% 属额外增伤独立乘区（与强能相乘）。"
)

VIRTUAL_LEVEL_TEXT = (
    "【本条涉及「视为/虚拟等级」·边界规则】\n"
    "虚拟能力等级（逆命之威、弥沦之镜、攻击时视弱为强 等）**只改数值计算**，"
    "**不改状态判定、不改按级数结算**：\n"
    "· 吃不到：古龙/冰王的「视为强化」不满足强能宝石「处于能力提升状态」→ 吃不到 25%。\n"
    "· 拿不走：虚拟强化不会被对手消强/无视强化吃掉；衔烛按级吸只认真实弱化级数。"
)

COMBO_DISCIPLINE_TEXT = (
    "【本条涉及连击·必须按新版连击公式，禁止口算近似】\n"
    "公式：[(等级×0.4+2)×**面板威力**×攻击÷防御÷50+2]×本系×克制×浮动(217~255)/255"
    "×暴击抗性×暴击系数×**连击次数**（全向下取整，浮动只掷一次，连击次数最后乘）。\n"
    "硬纪律：① 绝不能把「威力×次数」当单次高威力技能；② 给了攻防就调 seer_damage(hits=N) 实算；"
    "③ 别把先制数当连击数（一般为 1+先制等级，如先制 3 → 4 连）。"
)

ZHANDAO_SHIELD_TEXT = (
    "【战刀盾量】玩家说「血色和战之狂热都点了」时，护盾按 700 算（血色400 + 战之狂热6×50=300），"
    "炸盾 = 700吃盾 + 400碎盾 = 1100 固伤（过抗后按段算）+ 碎盾流血 80/回合；"
    "只点血色才按 400 盾、800 固伤。"
)

CHENXI_TIER_TEXT = (
    "【晨曦分档】对手晨曦套时先看粉伤是否把对手压过半血线——"
    "粉伤在红伤前结算，压过半线则晨曦减伤由 10% 翻为 20%，否则 10%。"
    "必须把「粉伤先结算→过半线→减伤翻倍」的因果链讲出来，别说成默认 20%。"
)

KONGYUAN_TEXT = (
    "【空元】先确认「告命」有没有失力宝石；失力流摆位＝二号叵告命（绑失力）/ 三号乂免控 / 四号卌阅世 / 一号仐150 / 五号卪第五，"
    "免控＝敕界归元、先手＝阅世、150＝神忏福音之章、强化＝告命诗途。"
    "失力宝石 1 级即可（靠 0 级弱化挂回合效果触发告命锁切）。"
)

# ════════════════════════════════════════════════════════════════════════
# 种子触发规则表：启动时 INSERT OR IGNORE 写入 kb.sqlite.trigger_rules，
# 后续可在库内直接增删改或开关，无需改动 Python 代码。
# ════════════════════════════════════════════════════════════════════════

DEFAULT_TRIGGER_RULES: list[dict[str, Any]] = [
    {
        "slug": "cold_king_combo",
        "title": "冰王强化接先手连击公式",
        "keywords": "冰王,冰魄,柯尔德,凝寒止喧,傲视千川,傲视,48",
        "require_any": "先手,凝寒止喧,傲视,强化接,连击",
        "exclude_any": "块钱,元,点,岁,号,分钟,小时,楼",
        "intent": "damage",
        "priority": 90,
        "content": COLD_KING_COMBO_TEXT,
    },
    {
        "slug": "virtual_level_boundary",
        "title": "视为与虚拟等级边界",
        "keywords": "视为,当作,算作,视弱为强,视强为弱,虚拟,处于能力提升,处于强化,无视强化",
        "require_any": "",
        "exclude_any": "",
        "intent": "",
        "priority": 80,
        "content": VIRTUAL_LEVEL_TEXT,
    },
    {
        "slug": "combo_formula",
        "title": "连击新版公式纪律",
        "keywords": "连击,几连,连段,二连,三连,四连,五连,2连,3连,4连,5连,多段,连打",
        "require_any": "",
        "exclude_any": "",
        "intent": "damage",
        "priority": 85,
        "content": COMBO_DISCIPLINE_TEXT,
    },
    {
        "slug": "crown_mint_table",
        "title": "冠名刻印整词对照表",
        "keywords": "冠名",
        "require_any": "",
        "exclude_any": "",
        "intent": "",
        "priority": 85,
        "content": CROWN_MINT_TABLE,
    },
    {
        "slug": "zhandao_shield",
        "title": "战刀盾量与碎盾口径",
        "keywords": "血色,战之狂热,战刀,炸盾,碎盾,英卡洛斯",
        "require_any": "",
        "exclude_any": "",
        "intent": "damage",
        "priority": 80,
        "content": ZHANDAO_SHIELD_TEXT,
    },
    {
        "slug": "chenxi_tier",
        "title": "晨曦半血减伤分档因果链",
        "keywords": "晨曦",
        "require_any": "伤,减伤,半血,粉伤,红伤,能秒,抗性,算",
        "exclude_any": "",
        "intent": "damage",
        "priority": 75,
        "content": CHENXI_TIER_TEXT,
    },
    {
        "slug": "kongyuan_layout",
        "title": "空元失力流摆位与代称",
        "keywords": "空元,告命",
        "require_any": "",
        "exclude_any": "",
        "intent": "",
        "priority": 75,
        "content": KONGYUAN_TEXT,
    },
]

# 规则正文 vs 示例/算例拆分正则
_EXAMPLE_SECTION_RE = re.compile(
    r"(?:\n|^)\s*(?:【示例[^】]*】|【算例[^】]*】|算例[：:]|示例[：:]|举例[：:]|例\d?[：:])[\s\S]*$",
    re.M,
)


def strip_fact_examples(content: str, *, keep_examples: bool = False) -> tuple[str, bool]:
    """把 facts 中尾部的示例/算例段落与规则正文分离。

    默认剥离算例（避免模型把 1100 血/238 固伤当默认前提，同时省 30~60% 字数）；
    仅当玩家明确要求举例/算一遍（`keep_examples=True`）时保留全文。
    """
    text = str(content or "").strip()
    if keep_examples or len(text) < 50:
        return text, False
    m = _EXAMPLE_SECTION_RE.search(text)
    if not m:
        return text, False
    head = text[: m.start()].strip()
    # 防止把整条规则砍得过空（纯算例条目保留原文）
    if len(head) < 25:
        return text, False
    return head + "（算例已省略，需推演时调 seer_recall 看全文）", True


def _trait_default_block(msg: str) -> str:
    hits = [w for w in ("精神", "强袭", "坚硬") if w in msg]
    if not hits:
        return ""
    lines = ["【特性默认星级与乘区】"]
    if "精神" in hits:
        lines.append("· 精神（特攻增伤）：默认满星 8%（星0~5=3~8%），属**额外增伤**独立乘区。")
    if "强袭" in hits:
        lines.append("· 强袭（物攻增伤）：默认满星 8%（星0~5=3~8%），属**额外增伤**独立乘区。")
    if "坚硬" in hits:
        lines.append("· 坚硬（全伤减免）：默认 **10%**（星3 即封顶 10%，库内 12%/14% 不可信），属**额外减伤**（与晨曦连乘：1-(1-通用)×(1-额外)）。")
    logger.info("[赛尔注入] 特性默认值已注入 %s msg=%r", hits, msg[:26])
    return "\n".join(lines)


def _qiangneng_vs_qiangxi_block(msg: str) -> str:
    q_name = "强能" in msg
    x_name = "强袭" in msg or "精神" in msg
    if not (q_name or x_name):
        return ""
    lines = ["【强能 vs 强袭/精神乘区辨析】"]
    if q_name:
        lines.append("· 强能＝宝石：真实强化时伤害 +5~25%（满级 25%），属**通用增伤**（相加，虚拟强化不触发）。")
    if "强袭" in msg:
        lines.append("· 强袭＝特性：物攻 +3~8%，属**额外增伤**（与通用相乘）。")
    if "精神" in msg:
        lines.append("· 精神＝特性：特攻 +3~8%，属**额外增伤**（与通用相乘）。")
    lines.append("→ 口诀：强能进通用（相加），强袭/精神进额外（相乘）。")
    logger.info("[赛尔注入] 强能/强袭辨析已注入 msg=%r", msg[:26])
    return "\n".join(lines)


def _match_fallback_rules(msg: str, full_msg: str) -> list[str]:
    """当 mock kb 未提供 match_trigger_rules 时的兜底匹配逻辑。"""
    text = f"{msg}\n{full_msg}"
    out: list[str] = []
    for rule in sorted(DEFAULT_TRIGGER_RULES, key=lambda r: -int(r.get("priority") or 0)):
        kws = [k.strip() for k in str(rule.get("keywords") or "").split(",") if k.strip()]
        reqs = [k.strip() for k in str(rule.get("require_any") or "").split(",") if k.strip()]
        excs = [k.strip() for k in str(rule.get("exclude_any") or "").split(",") if k.strip()]
        if kws and not any(k in text for k in kws):
            continue
        if reqs and not any(k in text for k in reqs):
            continue
        if excs and any(k in text for k in excs):
            # 若仅命中纯数字弱词（如 "48"）且带排除词，直接跳过
            strong_kws = [k for k in kws if not k.isdigit()]
            if not any(k in text for k in strong_kws):
                continue
        out.append(str(rule["content"]))
    return out


def _facts_block(
    chat_facts: list[tuple[str, str]],
    *,
    keep_examples: bool = False,
    skip_topics: set[str] | None = None,
) -> str:
    pieces = ["【玩家已确认的规则·本条相关（优先于你记忆与原文推断）】"]
    budget = 6500 if not keep_examples else 8000
    single_max = 1200 if not keep_examples else 1500
    used = 0
    truncated = False
    stripped_cnt = 0
    skipped = skip_topics or set()

    for t, c in chat_facts:
        if t in skipped:
            pieces.append(f"- {t}：（上轮已注入，口径同上）")
            continue
        body, was_stripped = strip_fact_examples(c, keep_examples=keep_examples)
        if was_stripped:
            stripped_cnt += 1
        room = budget - used
        if room <= 120:
            truncated = True
            break
        cap = min(len(body), single_max, room)
        if len(body) > cap:
            truncated = True
            pieces.append(f"- {t}：{body[:cap]}…【本条已截断】")
        else:
            pieces.append(f"- {t}：{body}")
        used += cap

    if truncated:
        pieces.append(
            "注意：标了【本条已截断】的条目必须调 seer_recall 读全文再答，不准凭残句推测数值。"
        )
    pieces.append(
        "【使用约束】以上规则仅供核对与算数，勿整段复述；算例数字不是默认前提，玩家给了具体数值以玩家为准。"
    )
    rendered = "\n".join(pieces)
    logger.info(
        "[赛尔注入] 已注入 %d 条规则（%d 字，去算例=%d%s） 召回=%s",
        len(chat_facts),
        used,
        stripped_cnt,
        "，有截断" if truncated else "",
        "｜".join(t[:16] for t, _ in chat_facts[:3]),
    )
    return rendered


def build_local_source_texts(
    kb: Any,
    msg: str,
    full_msg: str,
    chat_facts: list[tuple[str, str]],
    *,
    intents: set[str] | None = None,
    context_pets: list[tuple[int, str]] | None = None,
    keep_examples: bool | None = None,
    recent_fact_topics: set[str] | None = None,
) -> list[str]:
    """根据消息内容、意图与本地知识库组装精简高信噪比的注入文本列表。"""
    out: list[str] = []
    active_intents = set(intents) if intents else classify_intent(full_msg or msg)
    want_ex = wants_examples(full_msg or msg) if keep_examples is None else bool(keep_examples)

    # 1. 巅峰池概览（仅命中池子关键词）
    pool_kw = [w for w in POOL_KEYWORDS if w in msg]
    if pool_kw:
        pools = kb.pool_list()
        brief = "｜".join(f"{p['label']} {len(p['pets'])} 只" for p in pools)
        try:
            pver = kb.pool_data_version()
        except Exception:
            pver = ""
        vline = f"（数据版本 {pver}）" if pver else ""
        pieces = [
            f"【本条涉及巅峰池·概览】{brief}{vline}",
            "要具体名单就调 seer_pool(pool=…)；数据来自手册 pvp.db。"
            "档期/版本只能引用上面时间，pvp.db 的 ban_* 档期字段为空，说「未标注」即可。",
        ]
        for w in pool_kw:
            hit = kb.pool_match(w)
            if hit:
                pieces.append(f"{hit['label']}名单（{len(hit['pets'])} 只）：" + "、".join(hit["pets"]))
        out.append("\n".join(pieces))

    # 2. 确定性克制前置计算
    try:
        tq = kb.type_query_answer(msg)
    except Exception:
        tq = ""
    if tq:
        out.append(tq)
        logger.info("[赛尔注入] 克制自动计算已注入 msg=%r", msg[:30])

    # 3. 特性/强能辨析（高密度短块）
    tb = _trait_default_block(msg)
    if tb:
        out.append(tb)
    qb = _qiangneng_vs_qiangxi_block(msg)
    if qb:
        out.append(qb)

    # 4. 数据化触发规则（优先读 kb.sqlite.trigger_rules，支持热编辑；兜底用内置种子）
    match_fn = getattr(kb, "match_trigger_rules", None)
    if callable(match_fn):
        try:
            trig_hits = match_fn(msg, full_msg)
        except Exception:
            trig_hits = _match_fallback_rules(msg, full_msg)
    else:
        trig_hits = _match_fallback_rules(msg, full_msg)
    for txt in trig_hits:
        if txt and txt not in out:
            out.append(txt)

    # 5. 官方词条定义
    try:
        terms = kb.glossary_terms_in(msg, max_n=5)
    except Exception:
        terms = []
    if terms:
        lines = ["【本条涉及的官方词条定义·以此为准】"]
        for t in terms:
            lines.append(f"- {t['name']}（{t['kind_label'][:30]}）：{t['desc'][:200]}")
        lines.append("注：kind1 专属名词仅为概要，判具体效果需再用 seer_soulmark 核对原文；未列出词条先调 seer_glossary。")
        out.append("\n".join(lines))

    # 6. 玩家已确认规则（带规则/算例分离 + 跨轮去重）
    if chat_facts:
        out.append(_facts_block(chat_facts, keep_examples=want_ex, skip_topics=recent_fact_topics))

    # 7. 本条提及（或追问上下文继承）的精灵精简卡片
    try:
        found = kb.pets_in_text(msg, 2)
    except Exception:
        found = []
    inherited_note = ""
    if not found and context_pets:
        found = list(context_pets[:2])
        inherited_note = "（承接上文讨论的精灵）"
    if found:
        cards = []
        for pid, pname in found:
            try:
                cards.append(f"- {pname}（#{pid}）：{kb.pet_card(pid)}")
            except Exception:
                continue
        if cards:
            out.append(
                f"【本条提到的精灵·本地库卡片{inherited_note}】\n"
                + "\n".join(cards)
                + "\n说明：只准在原始字段基础上回答，勿推测未写出的机制/倍率/判定顺序；细看原文调 seer_skill / seer_soulmark。"
            )

    # 8. 基础概念
    hits = kb.term_hits(msg, 4)
    if hits:
        piece = "\n".join(f"- {h['name']}：{h['desc']}（{h['src']}）" for h in hits)
        out.append("【本条提到的基础概念·直接用这个定义】\n" + piece)

    # 9. 精灵王第五技能核定
    if found and any(k in msg for k in ("精灵王", "是不是王", "什么王", "王者", "王吗")):
        try:
            king_lines = []
            for pid, pname in found[:2]:
                ks = kb.king_status(pid)
                if ks.get("is_king"):
                    why = "；".join(ks.get("why") or []) or "第五带不微弱"
                    king_lines.append(
                        f"- {pname}（#{pid}）是精灵王"
                        + (f"，身份={ks['role']}" if ks.get("role") else "")
                        + f"。依据：{why}"
                    )
                else:
                    king_lines.append(
                        f"- {pname}（#{pid}）不是精灵王"
                        + ("（名册里也没有）" if not ks.get("known") else "")
                        + "。依据：第五不带「伤害不会出现微弱」"
                    )
            if king_lines:
                out.append("【精灵王核定·按第五技能判据】\n" + "\n".join(king_lines))
        except Exception:
            pass

    # 10. 精简稳定底座 + 按意图加载对应微卡（比原先每轮 1360 字底座瘦身 55~75%）
    out.append(MINIMAL_CORE_TEXT)
    if "damage" in active_intents:
        out.append(DAMAGE_CARD_TEXT)
    if "build" in active_intents:
        out.append(BUILD_CARD_TEXT)
    if "pvp" in active_intents:
        out.append(PVP_CARD_TEXT)
    if "lookup" in active_intents:
        out.append(LOOKUP_CARD_TEXT)

    # 11. 配置意图细分（现算 vs 群友投稿）
    cfgw = ("配置", "配装", "怎么配", "配置图", "面板图", "抄作业", "怎么搭")
    genw = ("生成", "算一张", "算一下", "帮我算", "画一张", "画个", "按刻印")
    if any(k in full_msg for k in cfgw):
        out.append(CONFIG_GEN_TEXT if any(k in full_msg for k in genw) else CONFIG_UPLOAD_FIRST_TEXT)

    return out
