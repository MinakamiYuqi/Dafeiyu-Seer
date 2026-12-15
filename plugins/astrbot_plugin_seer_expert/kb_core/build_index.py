# -*- coding: utf-8 -*-
"""离线预编译索引引擎（零 AstrBot 依赖，1~2 秒跑完全库）。

物化 3 张高速索引表进 `kb.sqlite`（不修改 seerapi.sqlite，支持人工覆盖层）：
  1. `idx_skill_tags`    ：全库 27,000+ 技能的功能标签（免控/弹控/弱免/强化/吸血/回血/控制/次免）
  2. `idx_soulmod`       ：全库 4,000+ 精灵魂印派生结构化参数（支持 manual_override=1 人工覆盖）
  3. `idx_unified_alias` ：统一别名视图（kb.pet_alias > aliases_local_overlay > aliases.sqlite）
  4. `idx_meta`          ：源文件指纹与构建统计（mtime 未变且版本一致时可跳过）

可被 `data_sync.py` 同步后自动调用，也可直接 CLI 执行：
    python kb_core/build_index.py --audit
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Iterable

logger = logging.getLogger(__name__)

INDEX_SCHEMA_VERSION = "2026-12-15-v1"

# ---------------------------------------------------------------------------
# 技能功能标签规则（唯一真源，moveset_service.py 复用此定义）
# ---------------------------------------------------------------------------
FUNC_PAT: dict[str, list[str]] = {
    "免控": [r"免疫(?:并反弹)?(?:所有)?(?:受到的)?异常", r"免疫所有异常", r"免疫异常"],
    "弹控": [r"(?:免疫并)?反弹(?:所有)?(?:受到的)?异常"],
    "弱免": [r"免疫(?:能力下降|受到的?弱化|所有能力下降)"],
    "强化": [
        r"全属性\+(?:1|2)",
        r"全属性提升",
        r"(?:攻击|防御|特攻|特防|速度|命中)(?:等级)?\+(?:1|2)",
    ],
    "吸血": [r"吸取对手(?:最大)?体力", r"吸取对手最大体力的"],
    "回血": [r"恢复自身(?:最大)?体力", r"恢复自身全部体力"],
    "控制": [
        r"(?:令|使)对手[^，。；]{0,8}(?:睡眠|麻痹|害怕|疲惫|石化|冰冻|"
        r"烧伤|中毒|混乱|寄生|诅咒|空定)"
    ],
}

_FUNC_PAT_COMPILED: dict[str, list[re.Pattern[str]]] = {
    k: [re.compile(p) for p in pats] for k, pats in FUNC_PAT.items()
}
_CIMIAN_RE = re.compile(r"免疫下?\d?次[^，。；]{0,8}异常")
_COND_WORDS = ("则", "若", "成功", "失败", "未触发", "低于", "高于", "消耗", "命中后")

_SOULMOD_PCT_RE = re.compile(r"消耗\s*(\d+)\s*%\s*的?体力上限.{0,24}提升")
_SOULMOD_DDEF_RE = re.compile(r"双防值(?:的)?\s*(\d+)\s*%\s*提升至")


def has_uncond_cimian(effect_text: str) -> bool:
    for m in _CIMIAN_RE.finditer(effect_text):
        prefix = effect_text[max(0, m.start() - 12) : m.start()]
        if not any(w in prefix for w in _COND_WORDS):
            return True
    return False


def extract_skill_funcs(effects: Iterable[str]) -> set[str]:
    """从技能效果描述列表提取功能标签集合。"""
    hit: set[str] = set()
    for e in effects or ():
        if not e:
            continue
        for name, pats in _FUNC_PAT_COMPILED.items():
            if name == "强化":
                for p in pats:
                    if p.search(e):
                        plus = e.find("+")
                        head = e[max(0, plus - 12) : plus] if plus >= 0 else ""
                        if "对手" in head:
                            continue
                        hit.add("强化")
                        break
                continue
            if any(p.search(e) for p in pats):
                hit.add(name)
        if has_uncond_cimian(e):
            hit.add("次免")
    return hit


def parse_soulmod_from_desc(text: str) -> dict[str, Any]:
    """从魂印原文解析派生类型（唯一真源，detect_soulmod 与离线构建共用）。"""
    out: dict[str, Any] = {}
    if not text:
        return out
    if "所有能力值变为所有能力值之和的一半" in text or "能力值之和的一半" in text:
        out["average"] = True
        out["reason"] = "魂印「所有能力值变为总和的一半」"
        return out
    m = _SOULMOD_PCT_RE.search(text)
    if m:
        out["pct"] = int(m.group(1)) / 100.0
        out["reason"] = f"魂印「消耗{m.group(1)}%体力上限换属性」"
        return out
    m2 = _SOULMOD_DDEF_RE.search(text)
    if m2:
        out["double_def_pct"] = int(m2.group(1)) / 100.0
        out["reason"] = f"魂印「双防值{m2.group(1)}%提升至速度外的能力值」"
        return out
    if "英雄之耀" in text:
        out["atk_diff_flag"] = True
        out["reason"] = "魂印含「英雄之耀」（双攻差型，层数需确认）"
        return out
    return out


# ---------------------------------------------------------------------------
# 索引 DDL
# ---------------------------------------------------------------------------
INDEX_DDL = """
CREATE TABLE IF NOT EXISTS idx_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS idx_skill_tags (
    skill_id INTEGER PRIMARY KEY,
    tags_json TEXT NOT NULL,
    is_atk INTEGER NOT NULL DEFAULT 0,
    power INTEGER NOT NULL DEFAULT 0,
    priority INTEGER NOT NULL DEFAULT 0,
    effect_count INTEGER NOT NULL DEFAULT 0,
    owners INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS idx_soulmod (
    pet_id INTEGER PRIMARY KEY,
    pet_name TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL,
    value REAL NOT NULL DEFAULT 0,
    reason TEXT NOT NULL DEFAULT '',
    manual_override INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS idx_unified_alias (
    alias TEXT NOT NULL,
    pet_id INTEGER NOT NULL,
    source TEXT NOT NULL,
    priority INTEGER NOT NULL DEFAULT 50,
    PRIMARY KEY (alias, source)
);
CREATE INDEX IF NOT EXISTS idx_ua_alias ON idx_unified_alias(alias);
CREATE INDEX IF NOT EXISTS idx_ua_pet_id ON idx_unified_alias(pet_id);
"""


def ensure_index_tables(kb_conn: Any) -> None:
    kb_conn.executescript(INDEX_DDL)
    kb_conn.commit()


def _file_sig(path: str | Path | None) -> str:
    if not path:
        return ""
    p = Path(path)
    try:
        st = p.stat()
        return f"{st.st_size}:{int(st.st_mtime)}"
    except OSError:
        return ""


def _read_meta(kb_conn: Any) -> dict[str, str]:
    try:
        rows = kb_conn.execute("SELECT key, value FROM idx_meta").fetchall()
        return {str(k): str(v) for k, v in rows}
    except sqlite3.Error:
        return {}


def build_compiled_index(
    seer_path: str | Path,
    kb_conn: Any,
    *,
    force: bool = False,
) -> dict[str, Any]:
    """在 kb_conn 上物化全部离线预编译索引，返回构建统计。"""
    t0 = time.perf_counter()
    ensure_index_tables(kb_conn)

    seer_p = Path(seer_path)
    if not seer_p.is_file():
        return {"ok": False, "error": f"seerapi.sqlite 不存在：{seer_p}"}

    base_dir = seer_p.parent
    aliases_p = base_dir / "aliases.sqlite"
    overlay_p = base_dir / "aliases_local_overlay.sqlite"

    sig = json.dumps(
        {
            "v": INDEX_SCHEMA_VERSION,
            "seerapi": _file_sig(seer_p),
            "aliases": _file_sig(aliases_p),
            "overlay": _file_sig(overlay_p),
        },
        sort_keys=True,
    )
    meta = _read_meta(kb_conn)
    if not force and meta.get("source_sig") == sig:
        try:
            counts = json.loads(meta.get("counts_json") or "{}")
        except Exception:
            counts = {}
        return {"ok": True, "skipped": True, "elapsed_ms": 0.0, **counts}

    scon = sqlite3.connect(f"file:{seer_p}?mode=ro", uri=True, timeout=10)
    try:
        # 1. 预编译全库技能功能标签
        eff_by_skill: dict[int, list[str]] = {}
        try:
            for sid, info in scon.execute(
                "SELECT l.skill_id, e.info "
                "FROM skilleffectlink l "
                "JOIN skill_effect_in_use e ON e.id = l.effect_in_use_id"
            ):
                if info:
                    eff_by_skill.setdefault(int(sid), []).append(str(info))
        except sqlite3.Error as exc:
            logger.warning("[build_index] 读取 skilleffectlink 失败：%s", exc)

        owners_by_skill: dict[int, int] = {}
        try:
            for sid, cnt in scon.execute(
                "SELECT skill_id, COUNT(DISTINCT pet_id) FROM skillinpetorm GROUP BY skill_id"
            ):
                owners_by_skill[int(sid)] = int(cnt or 0)
        except sqlite3.Error:
            pass

        skill_rows: list[tuple[int, str, int, int, int, int, int]] = []
        try:
            for sid, power, prio, cat_id, info in scon.execute(
                "SELECT id, COALESCE(power,0), COALESCE(priority,0), "
                "COALESCE(category_id,0), COALESCE(info,'') FROM skill"
            ):
                sid_i = int(sid)
                effs = eff_by_skill.get(sid_i)
                if not effs and info:
                    effs = [str(info)]
                tags = sorted(extract_skill_funcs(effs or ()))
                is_atk = 1 if int(cat_id or 0) in (1, 2) else 0
                skill_rows.append(
                    (
                        sid_i,
                        json.dumps(tags, ensure_ascii=False),
                        is_atk,
                        int(power or 0),
                        int(prio or 0),
                        len(effs or ()),
                        owners_by_skill.get(sid_i, 0),
                    )
                )
        except sqlite3.Error as exc:
            logger.warning("[build_index] 读取 skill 失败：%s", exc)

        # 2. 预编译全库魂印派生
        pet_names: dict[int, str] = {}
        try:
            for pid, pname in scon.execute("SELECT id, name FROM pet"):
                pet_names[int(pid)] = str(pname or "")
        except sqlite3.Error:
            pass

        sm_text_by_pet: dict[int, list[str]] = {}
        try:
            for pid, desc in scon.execute(
                "SELECT l.pet_id, s.desc "
                "FROM petsoulmarklink l "
                "JOIN soulmark s ON s.id = l.soulmark_id"
            ):
                if desc:
                    sm_text_by_pet.setdefault(int(pid), []).append(str(desc))
        except sqlite3.Error as exc:
            logger.warning("[build_index] 读取 petsoulmarklink 失败：%s", exc)

        soulmod_rows: list[tuple[int, str, str, float, str]] = []
        for pid, descs in sm_text_by_pet.items():
            parsed = parse_soulmod_from_desc(" ".join(descs))
            if not parsed:
                continue
            if parsed.get("average"):
                kind, val = "average", 1.0
            elif parsed.get("pct"):
                kind, val = "pct", float(parsed["pct"])
            elif parsed.get("double_def_pct"):
                kind, val = "double_def_pct", float(parsed["double_def_pct"])
            elif parsed.get("atk_diff_flag"):
                kind, val = "atk_diff_flag", 1.0
            else:
                continue
            soulmod_rows.append((pid, pet_names.get(pid, ""), kind, val, str(parsed.get("reason") or "")))
    finally:
        scon.close()

    # 3. 汇总多源别名进统一视图
    alias_rows: list[tuple[str, int, str, int]] = []
    # (a) kb.pet_alias（人工登记，优先级最高 100）
    try:
        for al, pid in kb_conn.execute("SELECT alias, pet_id FROM pet_alias").fetchall():
            a = str(al or "").strip()
            if a and pid:
                alias_rows.append((a, int(pid), "kb_pet_alias", 100))
    except sqlite3.Error:
        pass

    # (b) aliases_local_overlay.sqlite（本地覆盖，优先级 80）与 aliases.sqlite（上游主库，优先级 60）
    for src_name, fpath, prio in (
        ("aliases_overlay", overlay_p, 80),
        ("aliases_main", aliases_p, 60),
    ):
        if not fpath.is_file():
            continue
        try:
            acon = sqlite3.connect(f"file:{fpath}?mode=ro", uri=True, timeout=5)
        except sqlite3.Error:
            continue
        try:
            for al, tid in acon.execute("SELECT name, target_id FROM pet_aliases").fetchall():
                a = str(al or "").strip()
                if a and tid:
                    alias_rows.append((a, int(tid), src_name, prio))
        except sqlite3.Error:
            pass
        finally:
            acon.close()

    # 写入 kb.sqlite（保留 manual_override=1 的魂印人工项）
    kb_conn.execute("DELETE FROM idx_skill_tags")
    kb_conn.executemany(
        "INSERT INTO idx_skill_tags(skill_id, tags_json, is_atk, power, priority, effect_count, owners) "
        "VALUES(?,?,?,?,?,?,?)",
        skill_rows,
    )

    manual_pids = {
        int(r[0])
        for r in kb_conn.execute("SELECT pet_id FROM idx_soulmod WHERE manual_override=1").fetchall()
    }
    kb_conn.execute("DELETE FROM idx_soulmod WHERE manual_override=0")
    kb_conn.executemany(
        "INSERT OR IGNORE INTO idx_soulmod(pet_id, pet_name, kind, value, reason, manual_override) "
        "VALUES(?,?,?,?,?,0)",
        [r for r in soulmod_rows if r[0] not in manual_pids],
    )

    kb_conn.execute("DELETE FROM idx_unified_alias")
    kb_conn.executemany(
        "INSERT OR REPLACE INTO idx_unified_alias(alias, pet_id, source, priority) VALUES(?,?,?,?)",
        alias_rows,
    )

    counts = {
        "skills": len(skill_rows),
        "skills_with_tags": sum(1 for r in skill_rows if r[1] != "[]"),
        "soulmods": len(soulmod_rows) + len(manual_pids),
        "aliases": len(alias_rows),
    }
    meta_rows = [
        ("version", INDEX_SCHEMA_VERSION),
        ("source_sig", sig),
        ("built_at", str(int(time.time()))),
        ("counts_json", json.dumps(counts, ensure_ascii=False)),
    ]
    kb_conn.executemany(
        "INSERT OR REPLACE INTO idx_meta(key, value) VALUES(?,?)", meta_rows
    )
    kb_conn.commit()

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    logger.info(
        "[build_index] 离线索引构建完成（%.1f ms）：技能 %d（含标签 %d）/ 魂印派生 %d / 统一别名 %d",
        elapsed_ms,
        counts["skills"],
        counts["skills_with_tags"],
        counts["soulmods"],
        counts["aliases"],
    )
    return {"ok": True, "skipped": False, "elapsed_ms": elapsed_ms, **counts}


def audit_compiled_index(kb_conn: Any) -> dict[str, Any]:
    """对物化后的索引做全库体检：魂印派生清单 + 跨源别名冲突检查。"""
    ensure_index_tables(kb_conn)
    meta = _read_meta(kb_conn)
    soulmods = [
        {"pet_id": r[0], "pet_name": r[1], "kind": r[2], "value": r[3], "reason": r[4], "manual": bool(r[5])}
        for r in kb_conn.execute(
            "SELECT pet_id, pet_name, kind, value, reason, manual_override "
            "FROM idx_soulmod ORDER BY kind, pet_id"
        ).fetchall()
    ]
    # 查找同一外号指向多个不同 pet_id 的跨源冲突
    conflicts: list[dict[str, Any]] = []
    by_alias: dict[str, list[tuple[int, str, int]]] = {}
    for al, pid, src, prio in kb_conn.execute(
        "SELECT alias, pet_id, source, priority FROM idx_unified_alias ORDER BY priority DESC"
    ).fetchall():
        by_alias.setdefault(str(al), []).append((int(pid), str(src), int(prio)))
    for al, items in sorted(by_alias.items()):
        pids = {x[0] for x in items}
        if len(pids) > 1:
            conflicts.append(
                {"alias": al, "targets": [{"pet_id": p, "source": s, "priority": pr} for p, s, pr in items]}
            )
    try:
        counts = json.loads(meta.get("counts_json") or "{}")
    except Exception:
        counts = {}
    return {
        "version": meta.get("version", ""),
        "built_at": meta.get("built_at", ""),
        "counts": counts,
        "soulmods": soulmods,
        "alias_conflicts": conflicts,
    }


def _cli() -> int:
    ap = argparse.ArgumentParser(description="赛尔号离线预编译索引构建与全库审计工具")
    ap.add_argument("--seer", default="", help="seerapi.sqlite 路径（默认自动探测）")
    ap.add_argument("--kb", default="", help="kb.sqlite 路径（默认自动探测）")
    ap.add_argument("--force", action="store_true", help="忽略 mtime 指纹强制全量重建")
    ap.add_argument("--audit", action="store_true", help="输出魂印派生清单与跨源别名冲突体检")
    args = ap.parse_args()

    try:
        from .. import seer_paths
    except ImportError:
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        import seer_paths  # type: ignore[no-redef]

    seer_path = args.seer or seer_paths.find_seerapi_db()
    kb_path = args.kb or str(seer_paths.plugin_data_dir("astrbot_plugin_seer_expert") / "kb.sqlite")
    con = sqlite3.connect(kb_path, timeout=15)
    try:
        res = build_compiled_index(seer_path, con, force=args.force)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        if args.audit:
            rep = audit_compiled_index(con)
            print(f"\n=== 魂印派生全库清单 ({len(rep['soulmods'])} 只) ===")
            for item in rep["soulmods"]:
                print(f"  #{item['pet_id']:4d} {item['pet_name']}  [{item['kind']}={item['value']}]  {item['reason']}")
            print(f"\n=== 跨源别名冲突 ({len(rep['alias_conflicts'])} 条，按优先级高者生效) ===")
            for c in rep["alias_conflicts"][:20]:
                t = ", ".join(f"{x['source']}→#{x['pet_id']}(p={x['priority']})" for x in c["targets"])
                print(f"  「{c['alias']}」: {t}")
    finally:
        con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
