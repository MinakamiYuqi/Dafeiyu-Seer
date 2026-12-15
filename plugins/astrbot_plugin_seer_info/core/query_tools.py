"""Extracted query service functions for seer_info LLM tools (stone, story, element)."""

from __future__ import annotations

from typing import Callable

from sqlalchemy import text as _text

from ..data import db_manager


def query_element_text(target: str, resolve_element_id: Callable[[str], tuple[int | None, str, str]]) -> str:
    """Query element/type combination metadata & matchup summary (text-only)."""
    sess = db_manager.get_all_sessions().get("seerapi")
    if sess is None:
        return "❌ seerapi 数据库还没加载完，等一会再问。"

    raw = (target or "").strip()
    if not raw:
        names = sess.execute(
            _text("select name from element_type_combination where secondary_id is null order by id")
        ).fetchall()
        return (
            "要查哪个属性？可以报属性名（"
            + "、".join(str(n[0]) for n in names)
            + "）、属性组合名（如「神秘轮回」），或者编号。"
        )

    cid, _label, err = resolve_element_id(raw)
    if err or cid is None:
        return err or f"没认出「{raw}」。"

    row = sess.execute(
        _text("select name, primary_id, secondary_id from element_type_combination where id = :i"),
        {"i": cid},
    ).fetchone()
    if not row:
        return f"属性组合编号 {cid} 在库里查不到。"
    cname, p1, p2 = row[0], row[1], row[2]

    etypes = {
        int(r[0]): str(r[1])
        for r in sess.execute(_text("select id, name from element_type")).fetchall()
    }

    lines = [f"【{cname}】", f"  组合编号：#{cid}"]
    if p2 is None:
        lines.append(f"  单属性编号：#{int(p1)}（{etypes.get(int(p1), '?')}）")
    else:
        lines.append(
            f"  主属性 {etypes.get(int(p1), '?')}（单属性编号 #{int(p1)}）"
            f" · 次属性 {etypes.get(int(p2), '?')}（#{int(p2)}）"
        )

    n_pet = sess.execute(
        _text("select count(*) from pet where type_id = :t"), {"t": cid}
    ).fetchone()[0]
    samples = sess.execute(
        _text("select name from pet where type_id = :t order by id limit 6"),
        {"t": cid},
    ).fetchall()
    line = f"  该属性的精灵：{n_pet} 只"
    if samples:
        line += "（" + "、".join(str(s[0]) for s in samples) + ("…" if n_pet > 6 else "") + "）"
    lines.append(line)

    if p2 is None:
        sid = int(p1)
        strong = sess.execute(
            _text(
                "select target_id, multiple from elementtyperelationorm "
                "where source_id = :s and multiple >= 2.0 order by target_id"
            ),
            {"s": sid},
        ).fetchall()
        weak = sess.execute(
            _text(
                "select source_id, multiple from elementtyperelationorm "
                "where target_id = :t and multiple >= 2.0 order by source_id"
            ),
            {"t": sid},
        ).fetchall()
        bad = sess.execute(
            _text(
                "select target_id, multiple from elementtyperelationorm "
                "where source_id = :s and multiple > 0 and multiple < 1.0 order by target_id"
            ),
            {"s": sid},
        ).fetchall()

        def _fmt(rs, idx: int) -> str:
            return "、".join(f"{etypes.get(int(r[idx]), '?')}×{r[1]:g}" for r in rs) or "无"

        lines.append(f"  克制：{_fmt(strong, 0)}")
        lines.append(f"  被克：{_fmt(weak, 0)}")
        lines.append(f"  打不动：{_fmt(bad, 0)}")
    else:
        # 修正：赛尔号双属性克制不是简单相乘，而是赛尔专用双属性组合规则（4x/取均值/无效折算）
        lines.append(
            "  （赛尔号双属性克制采用专用组合规则，非简单相乘；"
            "查具体倍率请发 `/属性 " + str(cname) + "` 或调用克制/伤害工具计算）"
        )

    return "\n".join(lines)


def query_stone_text(keyword: str) -> str:
    """Query Seer skill stones from seerapi."""
    sess = db_manager.get_all_sessions().get("seerapi")
    if sess is None:
        return "❌ seerapi 数据库还没加载完，等一会再问。"

    kw = (keyword or "").strip()
    if not kw:
        rows = sess.execute(
            _text(
                "select c.name, count(*) from skill_stone s "
                "left join skill_stone_category c on c.id = s.category_id "
                "group by c.name order by count(*) desc"
            )
        ).fetchall()
        total = sess.execute(_text("select count(*) from skill_stone")).fetchone()[0]
        return (
            f"技能石一共 {total} 块，按系别分：\n  "
            + "\n  ".join(f"{r[0]}（{r[1]} 块）" for r in rows)
            + "\n\n报一个名字比如「草石之力」或「S级火系」就能查具体效果。"
        )

    rows = sess.execute(
        _text(
            "select s.id, s.name, s.move_name, s.rank, s.power, s.max_pp, s.accuracy, "
            "       c.name from skill_stone s "
            "left join skill_stone_category c on c.id = s.category_id "
            "where s.name like :a or s.move_name like :b "
            "order by s.rank, s.id limit 6"
        ),
        {"a": f"%{kw}%", "b": f"%{kw}%"},
    ).fetchall()
    if not rows:
        return f"没找到含「{kw}」的技能石。可以报系别名，比如「草石之力」「S级火系」。"
    if len(rows) > 5:
        names = "、".join(str(r[1]) for r in rows[:6])
        return f"「{kw}」匹配到多块：{names}…。说得更具体一点。"

    out = []
    for sid, sname, mname, rank, power, pp, acc, cname in rows:
        out.append(f"【{sname}】→ 技能【{mname}】")
        out.append(f"  {cname or '?'} · {rank} 级 · 威力 {power} · PP {pp} · 命中 {acc}")
        effs = sess.execute(
            _text(
                "select e.prob, t.info from skill_stone_effect e "
                "left join skill_effect_type t on t.id = e.inner_id "
                "where e.skill_stone_id = :i order by e.prob desc, e.id"
            ),
            {"i": sid},
        ).fetchall()
        if effs:
            out.append(f"  效果（{len(effs)} 条）：")
            for prob, info in effs:
                pct = f"{float(prob) * 100:g}%" if prob is not None else "?"
                txt = (info or "（这条没有文字说明）").replace("\n", " ").strip()
                out.append(f"    {pct}  {txt}")
        else:
            out.append("  这块石头没有登记随机效果。")
        out.append("")
    return "\n".join(out).rstrip()


def query_story_text(pet: str, resolve_pets: Callable[[str], tuple[list, str]]) -> str:
    """Query official pet archive stories from seerapi."""
    sess = db_manager.get_all_sessions().get("seerapi")
    if sess is None:
        return "❌ seerapi 数据库还没加载完，等一会再问。"

    name = (pet or "").strip()
    if not name:
        n = sess.execute(
            _text("select count(distinct pet_id) from pet_archive_story_entry")
        ).fetchone()[0]
        return f"要查哪只精灵的剧情？目前 {n} 只精灵有收录（《永夜纪年》和《莱达物语》两本）。"

    pid = None
    if name.isdigit():
        row = sess.execute(
            _text("select id, name from pet where id = :i"), {"i": int(name)}
        ).fetchone()
        if row:
            pid, name = int(row[0]), str(row[1])
    if pid is None:
        try:
            pets, _matched = resolve_pets(name)
        except Exception as exc:  # noqa: BLE001
            return f"解析精灵名出错：{type(exc).__name__}: {exc}"
        if not pets:
            return f"库里没有叫「{name}」的精灵。"
        if len(pets) > 1:
            names = "、".join(f"{p.name}({p.id})" for p in pets[:5])
            return f"「{name}」匹配到多只：{names}。说得更具体一点。"
        pid, name = int(pets[0].id), str(pets[0].name)

    rows = sess.execute(
        _text(
            "select b.name, s.content from pet_archive_story_entry s "
            "left join pet_archive_story_book b on b.id = s.book_id "
            "where s.pet_id = :p order by s.id"
        ),
        {"p": pid},
    ).fetchall()
    if not rows:
        return f"【{name}】没有收录剧情（733 只里有它以外的那批）。"

    parts = []
    for book, content in rows:
        content_text = (content or "").replace("\\n", "\n").strip()
        if len(content_text) > 900:
            content_text = content_text[:900] + "…（后面还有，要完整的告诉我）"
        parts.append(f"【{name}】《{book or '图鉴'}》\n{content_text}")
    return "\n\n".join(parts)
