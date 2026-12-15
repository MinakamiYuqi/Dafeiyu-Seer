# -*- coding: utf-8 -*-
"""离线 Golden Eval 回归集：覆盖赛尔话题注入架构升级的全部关键场景。

验收维度：
1. 会话话题粘性（追问不失忆、闲聊优雅退出、TTL 过期）
2. 请求层工具门控（联网工具换 handler 拦截、不删 schema、不裁工具列表、不污染共享 ToolSet）
3. 意图微卡瘦身（简单查询不再灌 1360 字大底座）
4. 数据化 trigger_rules（热增改开关生效 + "48" 数字防误触）
5. 规则/算例分离与跨轮去重（默认剥离算例防污染，追问举例才展开）
6. FTS5 二元分词增量同步 + session_kv 跨重启持久化 + rules.md 路径回归
"""
from __future__ import annotations

from dataclasses import dataclass

from prompts.seer_rules import (
    BUILD_CARD_TEXT,
    CONFIG_GEN_TEXT,
    CONFIG_UPLOAD_FIRST_TEXT,
    DAMAGE_CARD_TEXT,
    LOOKUP_CARD_TEXT,
    MINIMAL_CORE_TEXT,
    PVP_CARD_TEXT,
    build_local_source_texts,
    strip_fact_examples,
)
from prompts.session_state import TopicStateManager, classify_intent
from prompts.tool_gate import apply_tool_gate


@dataclass
class _DummyTool:
    name: str
    handler: object = None


@dataclass
class _DummyToolSet:
    tools: list[_DummyTool]


@dataclass
class _DummyReq:
    func_tool: _DummyToolSet


# ------------------------------------------------------------ 1. 会话粘性状态机


def test_topic_state_followup_inherits_pet_and_intent():
    mgr = TopicStateManager(ttl_seconds=300)
    t0 = 1000.0
    mgr.update("group_1", pets=[(3432, "圣灵谱尼")], intents={"damage"}, fact_topics=["连击规则"], now=t0)

    sticky, ctx = mgr.is_sticky_match("group_1", "那如果对面1100血呢？", now=t0 + 25)
    assert sticky is True
    assert ctx is not None
    assert ctx.recent_pets == [(3432, "圣灵谱尼")]
    assert "damage" in ctx.last_intents

    # 闲聊退出词自动清粘性
    sticky2, _ = mgr.is_sticky_match("group_1", "晚安！", now=t0 + 30)
    assert sticky2 is False
    assert mgr.get("group_1", now=t0 + 31) is None


def test_topic_state_expires_after_ttl():
    mgr = TopicStateManager(ttl_seconds=60)
    mgr.update("u1", pets=[(3432, "圣灵谱尼")], intents={"build"}, now=100.0)
    sticky, ctx = mgr.is_sticky_match("u1", "把速度拉满", now=161.0)
    assert sticky is False
    assert ctx is None


# ------------------------------------------------------------ 2. 工具硬门控


def test_tool_gate_intercepts_web_without_mutating_shared_toolset():
    """2026-12-15 改版：不删联网工具 schema、不裁任何 seer 工具，只换 handler。

    对不上的名字（schema 变了）会让 prompt 前缀缓存整段失效 —— 见坑 71。
    """
    import asyncio

    async def _orig(event=None, **kwargs):
        return "ORIGINAL-REACHED"

    original_tools = [
        _DummyTool("grok_web_search", handler=_orig),
        _DummyTool("tavily_search", handler=_orig),
        _DummyTool("memory_recall"),
        _DummyTool("naigua_draw"),
        _DummyTool("seer_pet"),
        _DummyTool("seer_soulmark"),
        _DummyTool("seer_damage"),
        _DummyTool("seer_pvp"),
        _DummyTool("seer_roster"),
        _DummyTool("seer_config_card"),
    ]
    shared = _DummyToolSet(tools=list(original_tools))
    req = _DummyReq(func_tool=shared)

    res = apply_tool_gate(req, is_seer=True, strip_web=True)
    assert res["applied"] is True
    assert set(res["intercepted_web"]) == {"grok_web_search", "tavily_search"}
    # ★ 工具列表一个都没少、顺序也没变（前缀稳定）
    assert [t.name for t in req.func_tool.tools] == [t.name for t in original_tools]
    # 原共享 ToolSet 毫发无损：len 和原 handler 都没动
    assert len(shared.tools) == len(original_tools)
    assert shared.tools[0].handler is _orig
    # 被换的是浅拷贝：名字在、handler 变成拦截桩（调用返回拦截文案，不触原 handler）
    for name in ("grok_web_search", "tavily_search"):
        t = next(t for t in req.func_tool.tools if t.name == name)
        assert t is not next(o for o in original_tools if o.name == name)
        assert t.handler is not _orig
        msg = asyncio.run(t.handler(None))
        assert "已拦截" in msg
    # 其余工具原样（同一对象）—— 不再按意图裁掉 pvp/roster/damage/config
    for t in req.func_tool.tools:
        if t.name not in ("grok_web_search", "tavily_search"):
            assert any(t is o for o in original_tools), f"{t.name} 不该被裁/被换"
    kept = {t.name for t in req.func_tool.tools}
    assert {"seer_pvp", "seer_roster", "seer_damage", "seer_config_card"} <= kept


def test_tool_gate_noop_for_non_seer():
    ts = _DummyToolSet(tools=[_DummyTool("grok_web_search"), _DummyTool("seer_pet")])
    req = _DummyReq(func_tool=ts)
    res = apply_tool_gate(req, is_seer=False)
    assert res["applied"] is False
    assert {t.name for t in req.func_tool.tools} == {"grok_web_search", "seer_pet"}


def test_tool_gate_keeps_pvp_tools_for_unmentioned_group():
    """★ 2026-12-15：群里**不再要求 @**（11-19 就去掉了「必须@」）；
    且**不再按意图裁工具**（2026-12-15 与 gemini 对齐，坑 71 缓存账）。

    钉死两件事：签名里没有 is_group/is_mentioned（未@门控不复活）、
    也没有 intents/narrow_by_intent（意图裁切不复活）。
    """
    import inspect

    from prompts.tool_gate import apply_tool_gate as _gate

    sig = inspect.signature(_gate)
    assert "is_group" not in sig.parameters, "is_group 又被加回来了"
    assert "is_mentioned" not in sig.parameters, "is_mentioned 又被加回来了"
    assert "intents" not in sig.parameters, "intents 裁切参数又被加回来了"
    assert "narrow_by_intent" not in sig.parameters, "narrow_by_intent 又被加回来了"

    tools = [_DummyTool("seer_pvp"), _DummyTool("seer_roster"), _DummyTool("seer_pool")]
    req = _DummyReq(func_tool=_DummyToolSet(tools=list(tools)))
    apply_tool_gate(req, is_seer=True)
    kept = {t.name for t in req.func_tool.tools}
    assert {"seer_pvp", "seer_roster", "seer_pool"} <= kept, f"工具被裁了：{kept}"


# ------------------------------------------------------------ 3. 意图微卡瘦身


def test_intent_micro_cards_reduce_simple_lookup_bloat(k):
    msg = "圣灵谱尼魂印是什么"
    intents = classify_intent(msg)
    assert intents == {"lookup"}
    parts = build_local_source_texts(k, msg, msg, [], intents=intents)
    joined = "\n".join(parts)
    assert MINIMAL_CORE_TEXT in joined
    assert LOOKUP_CARD_TEXT in joined
    assert DAMAGE_CARD_TEXT not in joined
    assert BUILD_CARD_TEXT not in joined
    assert PVP_CARD_TEXT not in joined
    # 纪律底座部分总字数应远低于旧版 1360 字
    discipline_chars = sum(
        len(p) for p in parts if p in (MINIMAL_CORE_TEXT, LOOKUP_CARD_TEXT, DAMAGE_CARD_TEXT, BUILD_CARD_TEXT, PVP_CARD_TEXT)
    )
    assert discipline_chars < 550


def test_config_intent_distinguishes_upload_vs_generate(k):
    p_upload = "\n".join(build_local_source_texts(k, "奥斯卡怎么配", "奥斯卡怎么配", []))
    assert CONFIG_UPLOAD_FIRST_TEXT in p_upload
    assert CONFIG_GEN_TEXT not in p_upload

    p_gen = "\n".join(build_local_source_texts(k, "帮我生成奥斯卡配置图", "帮我生成奥斯卡配置图", []))
    assert CONFIG_GEN_TEXT in p_gen
    assert CONFIG_UPLOAD_FIRST_TEXT not in p_gen


# ------------------------------------------------------------ 4. 数据化 trigger_rules & 防误触


def test_trigger_rules_prevent_48_false_positive_and_support_hot_edit(kb_copy):
    # "48块钱先手付了" 不应误触发冰王连击公式
    casual = "我买了48块钱奶茶先手付了"
    hits_casual = kb_copy.match_trigger_rules(casual)
    assert not any("凝寒止喧" in h for h in hits_casual)

    # 真正的冰王 48 强化接先手应当命中
    real_q = "48强化接先手怎么算伤害"
    hits_real = kb_copy.match_trigger_rules(real_q)
    assert any("凝寒止喧" in h for h in hits_real)

    # 热新增一条规则，无需改代码立即生效
    kb_copy.upsert_trigger_rule(
        slug="golden_custom_rule",
        title="测试热规则",
        keywords="幻影测试词",
        content="【热规则命中】这是从 kb.sqlite.trigger_rules 热加载的。",
        priority=99,
    )
    parts = build_local_source_texts(kb_copy, "问一下幻影测试词怎么算", "问一下幻影测试词怎么算", [])
    assert any("热规则命中" in p for p in parts)

    # 热关闭后立即失效
    assert kb_copy.set_trigger_rule_enabled("golden_custom_rule", False) is True
    parts2 = build_local_source_texts(kb_copy, "问一下幻影测试词怎么算", "问一下幻影测试词怎么算", [])
    assert not any("热规则命中" in p for p in parts2)


# ------------------------------------------------------------ 5. 规则/算例分离 & 跨轮去重


def test_fact_example_stripping_and_dedup(k):
    sample = (
        "百分比伤害默认吃 35% 抗性，实扣 = floor(量×0.35)，多段逐段过抗再相加。"
        "该口径适用于所有粉伤技能。\n"
        "【示例·非默认前提】假设对手体力 1100，33% 粉伤=363，过抗扣127剩236。"
    )
    compact, stripped = strip_fact_examples(sample, keep_examples=False)
    assert stripped is True
    assert "1100" not in compact
    assert "实扣 = floor" in compact

    full, stripped2 = strip_fact_examples(sample, keep_examples=True)
    assert stripped2 is False
    assert "1100" in full

    # 跨轮去重：上一轮已注入过的 topic 本轮压缩为 1 行
    parts = build_local_source_texts(
        k,
        "那再算一下粉伤",
        "那再算一下粉伤",
        [("粉伤抗性口径", sample)],
        recent_fact_topics={"粉伤抗性口径"},
    )
    joined = "\n".join(parts)
    assert "上轮已注入" in joined
    assert "过抗扣127剩236" not in joined


# ------------------------------------------------------------ 6. FTS5 增量 + session_kv 跨重启 + rules.md


def test_fts5_incremental_recall_and_kv_persistence(kb_copy, tmp_path, data_dir):
    import db as db_mod

    # 1. 新增 fact 实时同步到 facts_fts 并被 facts_for_chat 命中
    kb_copy.remember("星蚀机制·星辉护盾", "星辉护盾每回合吸收固定伤害上限五百点，不受无视护盾影响。")
    got = kb_copy.facts_for_chat("星辉护盾吸收固定伤害上限是多少", limit=5, min_score=2)
    assert any(t == "星蚀机制·星辉护盾" for t, _ in got)

    # 2. session_kv 持久化在重新打开 SeerKnowledge 后依然存在
    kb_copy.kv_set("config_cache", "group_999", {"name": "圣灵谱尼", "suit": "裁决"}, ttl=3600)
    reopened = db_mod.SeerKnowledge(
        str(data_dir / "astrbot_plugin_seer_info" / "seerapi.sqlite"),
        kb_copy._kb_path,
    )
    try:
        restored = reopened.kv_get("config_cache", "group_999")
        assert restored == {"name": "圣灵谱尼", "suit": "裁决"}
        # 3. 验证 kb_core/facts_kb.py 修复后的 rules.md 路径能正确加载
        fv = reopened.facts_view("未触发")
        assert isinstance(fv.get("rules_text"), str)
    finally:
        reopened.close()


# ------------------------------------------------------------ 7. 扩展 Golden Eval 场景


def test_intent_classification_covers_damage_build_pvp_and_lookup():
    assert "damage" in classify_intent("圣灵谱尼150威力打草系能打多少红伤")
    assert "build" in classify_intent("灭战神决盖亚怎么配装刷什么学习力和刻印")
    assert "pvp" in classify_intent("查一下123456789巅峰战绩和限2投票")
    assert classify_intent("圣灵谱尼魂印是什么") == {"lookup"}


def test_multi_turn_sticky_chain_and_explicit_topic_switch():
    mgr = TopicStateManager(ttl_seconds=300)
    t0 = 5000.0
    mgr.update("g2", pets=[(4766, "灭战神决·盖亚")], intents={"damage"}, now=t0)

    # 连续两轮短追问持续命中并刷新
    ok1, ctx1 = mgr.is_sticky_match("g2", "那对面1100血呢？", now=t0 + 20)
    assert ok1 is True and ctx1 is not None
    mgr.update("g2", pets=ctx1.recent_pets, intents=ctx1.last_intents, now=t0 + 20)

    ok2, ctx2 = mgr.is_sticky_match("g2", "如果暴击呢", now=t0 + 45)
    assert ok2 is True and ctx2 is not None and ctx2.recent_pets == [(4766, "灭战神决·盖亚")]

    # 明确日常闲聊立刻退出粘性，不污染后续聊天
    ok3, _ = mgr.is_sticky_match("g2", "吃饭去啦", now=t0 + 50)
    assert ok3 is False
    assert mgr.get("g2", now=t0 + 51) is None


def test_tool_gate_preserves_order_and_blocks_all_web_variants():
    import asyncio

    async def _real_search(*a, **k):
        raise AssertionError("原始联网 handler 绝不允许被执行")

    names = [
        "web_search",
        "search_web",
        "duckduckgo_search",
        "seer_pet",
        "seer_player_config",
        "seer_config_card",
        "seer_damage",
    ]
    tools = [_DummyTool(n, handler=_real_search) for n in names]
    req = _DummyReq(func_tool=_DummyToolSet(tools=list(tools)))

    res = apply_tool_gate(req, is_seer=True, strip_web=True)
    assert [t.name for t in req.func_tool.tools] == names
    assert set(res["intercepted_web"]) == {"web_search", "search_web", "duckduckgo_search"}
    for wname in res["intercepted_web"]:
        t = next(x for x in req.func_tool.tools if x.name == wname)
        reply = asyncio.run(t.handler())
        assert "已拦截" in reply and "seer_*" in reply


def test_fact_example_stripping_keeps_examples_on_explicit_ask(k):
    sample = (
        "先后手判定严格遵循：必先等级优先于必先，必先优先于先制等级，先制等级相同时再比较当前速度面板；同速则由房主先手。\n"
        "举例：假设甲 450 速 vs 乙 450 速，房主甲先手。"
    )
    parts_default = build_local_source_texts(k, "先制相同谁先手", "先制相同谁先手", [("先手同级规则", sample)])
    joined_default = "\n".join(parts_default)
    assert "先制等级相同时再比较当前速度面板" in joined_default
    assert "450 速" not in joined_default

    parts_ask_ex = build_local_source_texts(k, "先制相同谁先手，举个例子", "先制相同谁先手，举个例子", [("先手同级规则", sample)])
    assert "450 速" in "\n".join(parts_ask_ex)
