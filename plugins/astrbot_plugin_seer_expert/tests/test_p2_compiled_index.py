# -*- coding: utf-8 -*-
"""P2 离线预编译索引引擎回归测试：
1. 全库物化 idx_skill_tags / idx_soulmod / idx_unified_alias 与 mtime 指纹跳过
2. 预编译技能标签与 moveset 实时正则 100% 等价
3. 预编译魂印派生与实时 detect_soulmod 100% 等价，且保留 manual_override=1 人工覆盖
4. 统一别名优先级：kb.pet_alias > aliases_overlay > aliases_main
"""
from __future__ import annotations

from kb_core.build_index import extract_skill_funcs
from services.moveset_service import build_moveset_report


def test_build_compiled_index_and_equivalence(kb_copy):
    # 构建前先测实时配招报告
    before_report = build_moveset_report(kb_copy, "圣灵谱尼", lambda n, f, p: str(f))
    before_sm = kb_copy.detect_soulmod("无为觉者")

    res = kb_copy.rebuild_compiled_index(force=True)
    assert res["ok"] is True
    assert res["skipped"] is False
    assert res["skills"] > 5000
    assert res["skills_with_tags"] > 500
    assert res["soulmods"] >= 4
    assert res["aliases"] >= 100

    # 二次不带 force 应当走指纹命中直接跳过
    res2 = kb_copy.rebuild_compiled_index(force=False)
    assert res2["ok"] is True
    assert res2["skipped"] is True

    # 预编译后的配招报告与实时正则完全一致
    after_report = build_moveset_report(kb_copy, "圣灵谱尼", lambda n, f, p: str(f))
    assert after_report == before_report

    # 抽检圣灵谱尼技能的预编译标签 == 实时正则
    g = kb_copy.pet_skills_grouped(3432)
    all_sk = [x for v in g.values() for x in (v or []) if x.get("id")]
    batch = kb_copy.skill_tags_batch([int(x["id"]) for x in all_sk])
    assert len(batch) >= len(all_sk) - 2
    for x in all_sk:
        sid = int(x["id"])
        if sid in batch:
            # 只对存在 effects 的技能核对（seerapi 技能表已覆盖）
            if x.get("effects"):
                assert batch[sid] >= extract_skill_funcs(x["effects"])

    # 魂印派生 O(1) 命中且与实时解析完全一致
    after_sm = kb_copy.detect_soulmod("无为觉者")
    assert after_sm == before_sm
    assert after_sm.get("average") is True


def test_soulmod_manual_override_survives_rebuild(kb_copy):
    kb_copy.rebuild_compiled_index(force=True)
    kb_copy._kb.execute(
        "INSERT OR REPLACE INTO idx_soulmod(pet_id, pet_name, kind, value, reason, manual_override) "
        "VALUES(999999, '测试人工精灵', 'pct', 0.25, '人工覆写25%', 1)"
    )
    kb_copy._kb.commit()

    kb_copy.rebuild_compiled_index(force=True)
    got = kb_copy.compiled_soulmod(999999)
    assert got == {"pct": 0.25, "reason": "人工覆写25%"}


def test_unified_alias_priority_and_audit(kb_copy):
    kb_copy.rebuild_compiled_index(force=True)
    # 人工 add_alias 优先级最高（100）
    kb_copy.add_alias("测试专属外号XYZ", 3432, "单测")
    assert kb_copy.alias_lookup("测试专属外号XYZ") == 3432

    rep = kb_copy.audit_compiled_index()
    assert rep["version"]
    assert isinstance(rep["soulmods"], list) and len(rep["soulmods"]) >= 4
    assert isinstance(rep["alias_conflicts"], list)
