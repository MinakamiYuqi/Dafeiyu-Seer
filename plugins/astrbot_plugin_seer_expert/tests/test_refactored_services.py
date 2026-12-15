# -*- coding: utf-8 -*-
"""回归守护：重构后拆分出的 prompts / services / render_core / manual_sync 模块。"""
from __future__ import annotations

import os
from pathlib import Path

from prompts.seer_rules import build_local_source_texts
from services.config_service import apply_config_tweak, prepare_config_card, solve_ev_targets
from services.damage_service import format_damage_report, parse_span_spec
from services.moveset_service import build_moveset_report
from services.tier_service import parse_tier_spec


def test_solve_ev_targets_is_sync_and_respects_cap(k):
    """P0 修复回归：原 main.py 中 _solve_ev_targets 为 async def 但未 await，现改为同步调用。"""
    res = solve_ev_targets(k, "圣灵谱尼", "sp_atk=max,rest=hp")
    assert isinstance(res, dict)
    assert "error" not in res
    assert res.get("ev")
    pairs = dict(p.split("=") for p in res["ev"].split(",") if "=" in p)
    total = sum(int(v) for v in pairs.values())
    assert 0 < total <= 510


def test_prepare_and_tweak_config_card(k):
    prep = prepare_config_card(k, name="圣灵谱尼", ev="sp_atk=max,rest=hp")
    assert prep["ok"] is True
    assert prep["view"]["found"] is True
    tweaked = apply_config_tweak(k, prep["cache"], "nature=保守,suit=裁决")
    assert tweaked["ok"] is True
    assert tweaked["cache"]["nature"] == "保守"
    assert tweaked["cache"]["suit"] == "裁决"


def test_moveset_service_builds_report(k):
    text = build_moveset_report(k, "圣灵谱尼", lambda pname, fixed, pid: f"{pname}:{fixed}")
    assert "圣灵谱尼" in text
    assert len(text) > 30


def test_damage_service_single_and_span(k):
    assert parse_span_spec("20~60") == list(range(20, 61))
    assert parse_span_spec("1") is None
    single = format_damage_report(k, power=150, atk=700, defense=450, attack_type="圣灵", defend_type="草")
    assert "【伤害计算】" in single
    span = format_damage_report(k, power=10, atk=700, defense=450, hits="2~4")
    assert "【区间推演】" in span


def test_tier_service_parses_both_formats():
    r1 = parse_tier_spec("夯:圣灵谱尼,无极圣武 顶级:艾夏拉 拉完了:皮皮")
    assert [x["tier"] for x in r1] == ["夯", "顶级", "拉完了"]
    r2 = parse_tier_spec("1.圣灵谱尼 2.艾夏拉 5.皮皮")
    assert [x["tier"] for x in r2] == ["夯", "顶级", "拉完了"]


def test_prompts_build_local_source_texts(k):
    parts = build_local_source_texts(
        k,
        "冰王强能和强袭的区别，连击怎么算",
        "冰王强能和强袭的区别，连击怎么算，帮我生成配置图",
        [],
    )
    joined = "\n".join(parts)
    assert "数据源纪律" in joined
    assert "强能" in joined and "强袭" in joined
    assert "新版连击公式" in joined
    assert "他要你算" in joined


def test_render_core_autoescape(tmp_path):
    import render_core

    tpl = tmp_path / "t.html"
    tpl.write_text("<div>{{ x }}</div>", encoding="utf-8")
    rendered = render_core.render_jinja(str(tmp_path), "t.html", {"x": "<script>alert(1)</script>"})
    assert "<script>" not in rendered
    assert "&lt;script&gt;" in rendered


def test_manual_sync_prune_backups(tmp_path):
    import manual_sync

    db = tmp_path / "pets.db"
    db.write_bytes(b"real-db")
    for i in range(5):
        p = tmp_path / f"pets.db.bak-2026120{i}-000000"
        p.write_bytes(b"x")
        os.utime(p, (1000 + i, 1000 + i))
    manual_sync._backup_and_prune(str(db), keep=3)
    left = sorted(f.name for f in tmp_path.glob("pets.db.bak-*"))
    assert len(left) == 3


def test_combat_formula_import_not_broken_by_package_move():
    """★ 2026-12-15 真机红：`kb_core/combat.py` 从 db.py 搬进 kb_core/ 后
    `from . import formula` 变成找 `kb_core.formula`（不存在），fallback
    `import formula` 只在 pytest 的 sys.path 下碰巧能成功 → 真机 `seer_damage`
    报 `No module named 'formula'`（bot 验出来的）。

    所以这里不看运行环境，直接钉源码：必须是 `..`（跨到插件根的 formula）。
    """
    from pathlib import Path

    src = (Path(__file__).resolve().parent.parent / "kb_core" / "combat.py").read_text(
        encoding="utf-8")
    lines = [ln.strip() for ln in src.splitlines()]
    assert "from .. import formula as _f" in lines, "kb_core/combat.py 的 formula 导入不是包上一级"
    # 只查 import 语句行（注释里提到旧写法不算）—— 上一版就被自己注释坑了
    assert not any(ln.startswith("from . import formula") for ln in lines), \
        "又写回了 `from . import formula`（kb_core 下会找不到）"


def test_dev_tools_service_security_and_callers(tmp_path):
    from pathlib import Path

    from services.dev_tools_service import (
        find_callers,
        read_code_file,
        resolve_code_path,
        write_dev_reply_file,
    )

    plugin_dir = str(Path(__file__).resolve().parents[1])
    p1, e1 = resolve_code_path("../secret.py", plugin_dir)
    assert p1 is None and ".." in e1
    p2, e2 = resolve_code_path("C:/Windows/win.ini", plugin_dir)
    assert p2 is None and "相对路径" in e2
    p3, e3 = resolve_code_path("db.py", plugin_dir)
    assert p3 is not None and not e3

    txt = read_code_file("arena_caliber.py", plugin_dir, pattern="eff_rate")
    assert "def eff_rate" in txt

    callers_txt = find_callers("eff_rate", plugin_dir)
    assert "被调用" in callers_txt

    ok, _info = write_dev_reply_file(str(tmp_path), "✅ 单测全过")
    assert ok is True
    assert "✅ 单测全过" in (tmp_path / "_dev_reply.md").read_text(encoding="utf-8")


def test_pet_query_service_equip_compare_handles_missing(k):
    from services.pet_query_service import (
        format_equip_compare,
        format_equip_report,
        format_mintmark_report,
    )

    # 混合已知与未知装备名不得抛 TypeError（修掉原 main.py 元组位序 bug）
    out = format_equip_compare(k, suits="圣芒,完全不存在的假套装XYZ")
    assert "圣芒" in out
    assert "查不到" in out

    eq = format_equip_report(k, "圣芒")
    assert "【套装】" in eq

    mm = format_mintmark_report(k, "九天")
    assert "【刻印·九天" in mm
