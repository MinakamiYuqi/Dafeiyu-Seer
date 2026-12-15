# -*- coding: utf-8 -*-
"""赛尔话题会话状态机（TTL 粘性 + 追问实体继承 + 粗粒度意图分类）。

解决的核心问题：
1. 追问失忆：第一句问「冰王强化接先手怎么算」，第二句追问「那 1100 血呢？」「打电系几倍？」
   时不再因为缺少精灵名/关键词而突然掉出赛尔注入。
2. 意图分流：把 1360 字大底座按 damage / build / pvp / lookup 拆成按需微卡，
   同时配合 tool_gate 在不改工具 schema（保住前缀缓存）的前提下硬拦截联网搜索。
3. 误触收敛：闲聊退出词（早安/晚安/吃饭等）自动结束粘性，避免污染日常聊天。
"""
from __future__ import annotations

import re
import time
from collections import OrderedDict
from dataclasses import dataclass, field

DEFAULT_STICKY_TTL = 300.0  # 5 分钟会话话题粘性
MAX_SESSIONS = 256

_DAMAGE_KWS = (
    "伤害", "红伤", "固伤", "粉伤", "真伤", "属性伤害", "连击", "几连", "连段",
    "二连", "三连", "四连", "五连", "2连", "3连", "4连", "5连", "多段", "连打",
    "抗性", "克制", "倍率", "几倍", "增伤", "减伤", "爆伤", "暴击", "浮动",
    "强能", "强袭", "精神", "坚硬", "晨曦", "战刀", "血色", "战之狂热", "炸盾", "碎盾",
    "斩杀", "能秒", "秒掉", "打多少", "能打", "扣多少", "多少血", "体力", "威力",
    "凝寒止喧", "傲视千川", "强化接先手", "先手伤害", "视弱为强", "视强为弱", "虚拟",
)

_BUILD_KWS = (
    "配置", "配装", "怎么配", "配置图", "面板图", "抄作业", "怎么搭",
    "配招", "带什么技能", "技能怎么带", "五格", "摆位", "空元", "告命",
    "刻印", "冠名", "学习力", "刷法", "怎么刷", "性格", "天赋", "战队",
    "套装", "称号", "目镜", "魂印派生", "均分", "双攻差", "体力20",
    "拉满", "改到", "换刻印", "换套装", "换性格", "宝石", "面板", "速度",
    "爆体", "爆攻", "爆盾", "高速", "双刃",
)

_PVP_KWS = (
    "战绩", "段位", "星数", "胜率", "胜场", "阵容", "出战", "待命", "米米号",
    "巅峰", "池子", "限二", "限三", "限零", "限2", "限3", "禁用池", "大师池",
    "专家池", "点池", "投票", "展示位", "榜单", "夯拉榜", "梯度图", "排榜",
    "谁在玩", "最强阵容", "竞技池", "圣战", "兑换码", "兑换", "绑定",
)

_LOOKUP_KWS = (
    "魂印", "技能", "效果", "词条", "名词", "术语", "定义", "机制", "判定",
    "未触发", "触发", "回合", "取整", "时点", "语法", "异常", "免疫", "封属",
    "精灵王", "是不是王", "什么王", "进化", "形态", "属性", "种族", "特性",
    "故事", "背景", "技能石", "专栏", "规则", "外号", "别名", "是什么", "怎么算",
)

_FOLLOWUP_CUES = (
    "那如果", "如果对面", "换成", "改成", "改为", "拉满", "调到", "改到",
    "呢？", "呢?", "打它", "它打", "这只", "这套", "那套", "那张", "再来",
    "再算", "重算", "加上", "减去", "不点抗性", "满抗性", "没点抗", "半血",
    "满血", "几倍", "能秒吗", "打得过", "多少血", "血呢", "怎么算", "为什么",
    "展开说", "算一遍", "举个例", "举例", "看第",
)

_OFFTOPIC_RE = re.compile(
    r"^\s*(?:早安|晚安|午安|早上好|晚上好|你好|哈喽|hello|hi|谢谢|多谢|好的|好滴|行吧|"
    r"哈哈+|笑死|草|牛逼|666|嗯嗯?|哦哦?|拜拜|走了|睡了|(?:去)?吃饭(?:了|去啦|去了)?|(?:去)?干饭(?:了|去啦|去了)?|摸鱼|天气怎么样)[!！。.~～?？\s]*$",
    re.I,
)

_WANT_EXAMPLE_KWS = ("举例", "举个例", "算一遍", "给我算", "展开说", "详细算", "算例", "演示")


@dataclass
class SessionContext:
    active_until: float = 0.0
    recent_pets: list[tuple[int, str]] = field(default_factory=list)
    last_intents: set[str] = field(default_factory=set)
    last_fact_topics: list[str] = field(default_factory=list)
    last_turn_at: float = 0.0
    turn_count: int = 0


def classify_intent(msg: str, fallback_intents: set[str] | None = None) -> set[str]:
    """把消息粗分成一个或多个意图集合：{damage, build, pvp, lookup}。"""
    t = str(msg or "")
    intents: set[str] = set()
    if any(k in t for k in _DAMAGE_KWS) or re.search(r"打.{1,8}(?:几倍|多少|能秒|伤害)", t):
        intents.add("damage")
    if any(k in t for k in _BUILD_KWS):
        intents.add("build")
    if any(k in t for k in _PVP_KWS):
        intents.add("pvp")
    if any(k in t for k in _LOOKUP_KWS):
        intents.add("lookup")
    if not intents:
        if fallback_intents:
            intents = set(fallback_intents)
        else:
            intents.add("lookup")
    return intents


def wants_examples(msg: str) -> bool:
    """判断用户是否明确要求看算例/展开推演。"""
    t = str(msg or "")
    return any(k in t for k in _WANT_EXAMPLE_KWS)


def looks_like_followup(msg: str) -> bool:
    """判断短消息是否像承接上一轮赛尔话题的追问。"""
    t = str(msg or "").strip()
    if not t or len(t) > 120:
        return False
    if _OFFTOPIC_RE.match(t):
        return False
    if any(c in t for c in _FOLLOWUP_CUES):
        return True
    # 如「1100血呢」「攻700防450」「那火系呢」「+2呢」
    if re.search(r"(?:^|[那要是再换改])\s*\d{2,4}\s*(?:血|体|攻|防|速|威|层|级|倍)", t):
        return True
    if t.startswith(("那", "要是", "如果", "把", "再", "换成", "改为")) and len(t) <= 45:
        return True
    return False


def looks_off_topic(msg: str) -> bool:
    """明显的纯日常寒暄，用于优雅退出赛尔粘性态。"""
    return bool(_OFFTOPIC_RE.match(str(msg or "")))


class TopicStateManager:
    """按会话（umo）维护短期赛尔话题粘性与最近精灵上下文。"""

    def __init__(self, ttl_seconds: float = DEFAULT_STICKY_TTL, max_sessions: int = MAX_SESSIONS) -> None:
        self.ttl = max(30.0, float(ttl_seconds))
        self.max_sessions = max(16, int(max_sessions))
        self._sessions: OrderedDict[str, SessionContext] = OrderedDict()

    def get(self, session_id: str, now: float | None = None) -> SessionContext | None:
        if not session_id:
            return None
        ctx = self._sessions.get(session_id)
        if ctx is None:
            return None
        ts = time.time() if now is None else now
        if ts > ctx.active_until:
            self._sessions.pop(session_id, None)
            return None
        self._sessions.move_to_end(session_id)
        return ctx

    def is_sticky_match(self, session_id: str, msg: str, now: float | None = None) -> tuple[bool, SessionContext | None]:
        """判断当前非显式赛尔消息是否应继承上一轮赛尔会话态。"""
        ctx = self.get(session_id, now=now)
        if ctx is None:
            return False, None
        if looks_off_topic(msg):
            # 明确闲聊退出，避免黏着不放
            self._sessions.pop(session_id, None)
            return False, None
        if looks_like_followup(msg):
            return True, ctx
        return False, ctx

    def update(
        self,
        session_id: str,
        *,
        pets: list[tuple[int, str]] | None = None,
        intents: set[str] | None = None,
        fact_topics: list[str] | None = None,
        now: float | None = None,
    ) -> SessionContext:
        ts = time.time() if now is None else now
        ctx = self._sessions.get(session_id) or SessionContext()
        ctx.active_until = ts + self.ttl
        ctx.last_turn_at = ts
        ctx.turn_count += 1
        if pets:
            # 保留最新的 2 只，不重复
            merged: list[tuple[int, str]] = []
            seen: set[int] = set()
            for pid, pname in list(pets) + list(ctx.recent_pets):
                if pid not in seen:
                    seen.add(pid)
                    merged.append((pid, pname))
                if len(merged) >= 2:
                    break
            ctx.recent_pets = merged
        if intents:
            ctx.last_intents = set(intents)
        if fact_topics is not None:
            ctx.last_fact_topics = list(fact_topics[:8])
        self._sessions[session_id] = ctx
        self._sessions.move_to_end(session_id)
        while len(self._sessions) > self.max_sessions:
            self._sessions.popitem(last=False)
        return ctx

    def clear(self, session_id: str) -> None:
        self._sessions.pop(session_id, None)
