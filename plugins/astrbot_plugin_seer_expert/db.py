"""赛尔号知识访问层：只读 SeerAPI 本地库 + 可写的问答记忆库。

设计原则：
1. 事实类问题全部走 SQL，不让模型凭空回忆；
2. 查不到就明确返回「未收录」，由模型去问人，答案写进 kb 库；
3. kb 库里的答案优先级高于静态库（人工校正过）。
"""
# ════════════════════════════════════════════════════════════════════════
# 数据源地图 —— 新鱼必读，别自己瞎摸（2026-11-02 整理）
# ════════════════════════════════════════════════════════════════════════
#
# 【一句话口诀】
#     一个词的定义   → manual_db/effectDes.db
#     一只精灵的数据 → seerapi.sqlite
#     一条实战结论   → kb.sqlite
#
# ── ① manual_db/*.db ── 官方词条手册（同步自游戏资源，最权威）
#    访问：self._open_manual(库名) → 临时只读连接，用完即关
#          self._manual_q(库名, sql) → 带解析缓存的单值查询
#
#     effectDes   640 条  ★官方词条总表，kind 分七类（名字照游戏客户端新 U 端的三个切换档：
#                          档① 精灵专属名词 / 档② 通用效果名词、时点名词 / 档③ 语法解释）：
#                          kind=0 免疫类      2   （镜像里没有；**两条都是空壳，只有标签没有正文**）
#                          kind=1 精灵专属名词 443（带 monster 精灵 id）
#                          kind=2 异常状态     91  （镜像只有 48，少 43 条）
#                          kind=3 伤害类型      1
#                          kind=4 语法解释     71  ← 未触发/执行/之后/然后/以/转化/全属性
#                          kind=5 时点名词     21  ← 回合开始时/被击败/登场时/使用技能时
#                          kind=6 通用效果名词 11  ← 秒杀/放逐/驱逐/闪避/最优系别（旧称「规则名词」）
#     effectIcon 2155 条  魂印图标 + 说明文本
#     effectInfo 2393 条  效果模板解析版
#     skill_effect 2347   技能效果语法模板（含 {0}{1} 参数占位）
#     buff       3537 条  通用 buff 词条（吸血/减伤/致命一击…）
#     mintmark   3837 条  刻印（MintMark + MintMarkClass）
#     pets       6539 条  巅峰池/精灵名映射（走 _manual_q）
#     pvp           9 条  巅峰池名单与截止时间（走 _manual_q）
#     skillTypes  139 条  技能类型（走 _manual_q）
#     te_xing     400 条  特性词条
#     effectag     20 条  效果标签
#     effectbuff    3 条  套装/印记
#
# ── ② seerapi.sqlite ── 第三方游戏数据镜像（61MB / 160 表，seer_info 每 60 分钟同步）
#    访问：self._q(sql) → 临时只读连接；★ 查不到表名/出错会静默返回 []，不报错
#    内容：pet / pet_base_stats / skill / skillinpetorm / soulmark /
#          elementtyperelationorm / mintmark / gem / suit / equip …
#
#    ⚠️ 坑 1：glossary_entry(595 条) 只是 effectDes 的子集镜像
#             异常状态只 48 条、没有免疫类。查词条优先 effectDes，
#             glossary_entry 仅作 fallback（万一 manual_db 缺失）。
#
#    ⚠️ 坑 2：pet_special_effect.primary_rule 会子串误挂
#             direct_pet_glossary → 精灵自己的名词，可信
#             text_exact_name     → 按字面匹配，中文无词边界，极易误挂
#             实例：「失体」挂到 199 只精灵，只因为魂印含「已损失体力值」
#                   真主人是 #4499 德布比特；古龙 #3524 真名词只有
#                   【逆命之威】【荒古之慑】两个
#             pet_effects() 已内置 _name_standalone 独立词校验，别绕过它直查。
#
# ── ③ kb.sqlite ── 玩家知识库（是「结论」，不是「官方定义」）
#    访问：self._kb（长连接，可写）
#    内容：facts 401 条玩家口述/实测结论 ／ doc_concepts 181 专栏概念
#          doc_rules 322 条条件→结论 ／ articles 31 篇专栏原文
#          pet_alias 俗称 ／ movesets 定型配招 ／ seen 查询痕迹
#
#    ⚠️ 引用 kb 的结论时要说清是「玩家结论」，别当官方判定通报。
#
# ── 已隔离（manual_db/_unused/，代码不查，别再用）──
#     ❌ 2026-11-02 此判断已作废：三个库经逐条比对，全部有 seerapi 没有的独有数据，
#        已恢复现役。教训：不能只看「代码有没有引用」就判定重复，必须比对内容字段。
#     moves.db 6.64MB      27376 条技能，比 seerapi.skill(27394) 多 8 个字段：
#                          EffectText / side_effect / side_effect_arg /
#                          friend_side_effect / ordinary / hide / atk_type / mon_id
#                          → seerapi 的 info 只是叙事化短描述，结构化效果字段在这
#     petEffectIcon.db 0.98MB  1200 条「专属特性」分层文本，按
#                          常驻效果 / 触发效果 / 限定效果 分段，
#                          seerapi 的 pet_special_effect 里没有这种分层表述
#     rich_text_tree.db 1.62MB  同上的树形结构版（level/sprites/segments/children）
#
# ── 技能效果的两个关键判读（别靠文案猜）──
#     ① 固有效果 vs 命中效果 → 看 seerapi.skill_effect_in_use.analyze_info
#        里的 [sprite name=iconInherent] 图标（52808 条中 1637 条带此图标）
#        判定函数见 _effect_lines()，输出前缀〔固有〕〔命中〕
#     ② 技能的完整结构化效果 → manual_db/moves.db 的 EffectText / side_effect 字段
#
# ════════════════════════════════════════════════════════════════════════
from __future__ import annotations

import logging
import ast
import os
import re
import shutil
import sqlite3
import threading
import time
from typing import Any

# 标准 logging，不用 astrbot.api.logger：seer-cli/seer.py 会直接 import 本模块，
# 那个环境里没有 astrbot，用插件 logger 会把 CLI 一起炸掉。
logger = logging.getLogger(__name__)

# kb.sqlite 是唯一不可再生的自建数据（不同步、不覆盖），破坏性写入前拍快照。
KB_BACKUP_KEEP = 10          # 保留最近 10 份
KB_BACKUP_MIN_INTERVAL = 60.0  # 同一分钟内只拍一次，避免高频写入刷爆目录
# delete_facts 护栏：关键词短且命中过多时，几乎一定是要误删。
DELETE_FACTS_MAX_HITS = 20
DELETE_FACTS_MIN_KEYWORD = 2

_STAT_KEYS = ("atk", "def", "sp_atk", "sp_def", "spd", "hp")


class _LockedSQLiteProxy:
    """Thread-safe proxy for a shared sqlite3.Connection guarded by an RLock.

    Ensures all 49+ `self._kb` read/write/commit operations across threads
    (including `asyncio.to_thread` callers) serialize safely without deadlocking
    nested `with self._lock:` blocks.
    """

    def __init__(self, conn: sqlite3.Connection, lock: threading.RLock) -> None:
        self._conn = conn
        self._lock = lock

    def execute(self, *args, **kwargs):
        with self._lock:
            return self._conn.execute(*args, **kwargs)

    def executemany(self, *args, **kwargs):
        with self._lock:
            return self._conn.executemany(*args, **kwargs)

    def executescript(self, *args, **kwargs):
        with self._lock:
            return self._conn.executescript(*args, **kwargs)

    def commit(self) -> None:
        with self._lock:
            self._conn.commit()

    def rollback(self) -> None:
        with self._lock:
            self._conn.rollback()

    def backup(self, *args, **kwargs):
        with self._lock:
            return self._conn.backup(*args, **kwargs)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __getattr__(self, name: str):
        return getattr(self._conn, name)



try:
    from .kb_core import (
        CombatMixin,
        FactsKBMixin,
        GlossaryAliasMixin,
        MintmarkGemMixin,
        PetsSkillsMixin,
        PoolsManualMixin,
        StatsBuildMixin,
    )
except ImportError:  # pragma: no cover - direct import by seer-cli / pytest
    from kb_core import (
        CombatMixin,
        FactsKBMixin,
        GlossaryAliasMixin,
        MintmarkGemMixin,
        PetsSkillsMixin,
        PoolsManualMixin,
        StatsBuildMixin,
    )


class SeerKnowledge(
    GlossaryAliasMixin,
    StatsBuildMixin,
    MintmarkGemMixin,
    PetsSkillsMixin,
    CombatMixin,
    PoolsManualMixin,
    FactsKBMixin,
):
    def __init__(self, seer_db_path: str, kb_db_path: str):
        self.seer_path = seer_db_path
        # 注意：不长期持有连接。seer_info/data_sync 会整体覆盖 seerapi.sqlite，
        # Windows 下持有句柄会导致写入失败（PermissionError）。
        self._seer = None
        self._pet_rows_cache: tuple[float, list[tuple[int, str]], dict[int, str]] | None = None
        os.makedirs(os.path.dirname(kb_db_path), exist_ok=True)
        # ★ 2026-11-17：首次安装时用随包的 kb_seed.sqlite 初始化知识库。
        #   必须在连库之前做，否则会先建出一个空库、种子就再也进不去了。
        self._bootstrap_kb_from_seed(kb_db_path)
        self._lock = threading.RLock()
        self._kb_path = kb_db_path
        _raw_kb = sqlite3.connect(kb_db_path, check_same_thread=False, timeout=5.0)
        try:
            _raw_kb.execute("PRAGMA busy_timeout=5000")
            _raw_kb.execute("PRAGMA synchronous=NORMAL")
        except sqlite3.Error:
            pass
        self._kb = _LockedSQLiteProxy(_raw_kb, self._lock)
        self._kb.executescript(
            """
            CREATE TABLE IF NOT EXISTS seen (
                key TEXT PRIMARY KEY,
                kind TEXT,
                count INTEGER NOT NULL DEFAULT 1,
                first_at REAL NOT NULL,
                last_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS summaries (
                key TEXT PRIMARY KEY,
                kind TEXT,
                src_hash TEXT,
                summary TEXT NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS pending (
                key TEXT PRIMARY KEY,
                question TEXT NOT NULL,
                created_at REAL NOT NULL,
                resolved INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS movesets (
                pet_id INTEGER PRIMARY KEY,
                skills TEXT NOT NULL,
                note TEXT,
                detail TEXT,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS facts (
                topic TEXT PRIMARY KEY,
                content TEXT NOT NULL,
                source TEXT,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS pet_alias (
                alias TEXT PRIMARY KEY,
                pet_id INTEGER NOT NULL,
                note TEXT,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS trigger_rules (
                slug TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                keywords TEXT NOT NULL,
                require_any TEXT NOT NULL DEFAULT '',
                exclude_any TEXT NOT NULL DEFAULT '',
                intent TEXT NOT NULL DEFAULT '',
                priority INTEGER NOT NULL DEFAULT 50,
                content TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS session_kv (
                ns TEXT NOT NULL,
                k TEXT NOT NULL,
                v TEXT NOT NULL,
                expires_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                PRIMARY KEY (ns, k)
            );
            """
        )
        self._kb.commit()
        self._trigger_rules_cache: tuple[float, list[dict[str, Any]]] | None = None
        self._fts_ready = False
        try:
            self._seed_default_trigger_rules()
        except Exception as exc:  # noqa: BLE001
            logger.debug("[kb] 初始化 trigger_rules 种子跳过: %s", exc)
        try:
            self._ensure_facts_fts()
        except Exception as exc:  # noqa: BLE001
            logger.debug("[kb] 初始化 facts_fts 索引跳过: %s", exc)
        try:
            try:
                from .kb_core.build_index import ensure_index_tables
            except ImportError:
                from kb_core.build_index import ensure_index_tables  # type: ignore[no-redef]
            ensure_index_tables(self._kb)
        except Exception as exc:  # noqa: BLE001
            logger.debug("[kb] 初始化离线预编译索引表跳过: %s", exc)

    # ---------------- 离线预编译索引访问 ----------------

    def rebuild_compiled_index(self, *, force: bool = False) -> dict[str, Any]:
        """物化技能标签、魂印派生与统一别名表进 kb.sqlite。"""
        try:
            from .kb_core.build_index import build_compiled_index
        except ImportError:
            from kb_core.build_index import build_compiled_index  # type: ignore[no-redef]
        return build_compiled_index(self.seer_path, self._kb, force=force)

    def audit_compiled_index(self) -> dict[str, Any]:
        try:
            from .kb_core.build_index import audit_compiled_index
        except ImportError:
            from kb_core.build_index import audit_compiled_index  # type: ignore[no-redef]
        return audit_compiled_index(self._kb)

    def skill_tags_batch(self, skill_ids: list[int]) -> dict[int, set[str]]:
        """批量 O(1) 读取离线预编译的技能功能标签；未命中者不在返回字典中。"""
        ids = [int(x) for x in set(skill_ids) if x]
        if not ids:
            return {}
        out: dict[int, set[str]] = {}
        try:
            import json as _json

            # SQLite 变量上限分块
            for i in range(0, len(ids), 400):
                chunk = ids[i : i + 400]
                ph = ",".join("?" for _ in chunk)
                rows = self._kb.execute(
                    f"SELECT skill_id, tags_json FROM idx_skill_tags WHERE skill_id IN ({ph})",
                    tuple(chunk),
                ).fetchall()
                for sid, tj in rows:
                    try:
                        out[int(sid)] = set(_json.loads(tj or "[]"))
                    except Exception:
                        out[int(sid)] = set()
        except Exception:
            return {}
        return out

    def compiled_soulmod(self, pet_id: int) -> dict[str, Any] | None:
        """从 idx_soulmod 读预编译魂印派生；返回 None 表示索引尚未构建。"""
        try:
            has_meta = self._kb.execute(
                "SELECT 1 FROM idx_meta WHERE key='version' LIMIT 1"
            ).fetchone()
            if not has_meta:
                return None
            row = self._kb.execute(
                "SELECT kind, value, reason FROM idx_soulmod WHERE pet_id=?",
                (int(pet_id),),
            ).fetchone()
            if not row:
                return {}
            kind, val, reason = str(row[0]), float(row[1] or 0), str(row[2] or "")
            if kind == "average":
                return {"average": True, "reason": reason}
            if kind == "pct":
                return {"pct": val, "reason": reason}
            if kind == "double_def_pct":
                return {"double_def_pct": val, "reason": reason}
            if kind == "atk_diff_flag":
                return {"atk_diff_flag": True, "reason": reason}
            return {}
        except Exception:
            return None


    def _bootstrap_kb_from_seed(self, kb_db_path: str) -> None:
        """首次安装：把随包带的 kb_seed.sqlite 复制成 kb.sqlite。

        ★ 只在目标库不存在时复制 —— **绝不覆盖**。
          使用者群里积累的 facts 是他自己的资产，升级插件不能动它。
        ★ 为什么需要：知识库（1495 条玩家结论 / 322 条文档规则 / 必先等级表）
          以前从没随包发布，别人装完这些查询全是空的。
        """
        if not kb_db_path or os.path.isfile(kb_db_path):
            return
        here = os.path.dirname(os.path.abspath(__file__))
        for name in ("kb_seed.sqlite", "kb.sqlite.seed"):
            seed = os.path.join(here, name)
            if not os.path.isfile(seed):
                continue
            try:
                os.makedirs(os.path.dirname(kb_db_path), exist_ok=True)
                shutil.copy2(seed, kb_db_path)
                logger.info("[赛尔] 已用随包种子初始化知识库：%s（%.1f MB）",
                            name, os.path.getsize(kb_db_path) / 1048576)
            except OSError as exc:  # noqa: BLE001
                logger.warning("[赛尔] 复制种子知识库失败（插件仍可运行，只是知识库为空）：%s", exc)
            return


    # ---------------- 备份保护 ----------------
    #
    # kb.sqlite 是 479 条 facts + pet_build 的家，seerapi/aliases 坏了能重下，它坏了没得救。
    # 破坏性写入（改配招 / 删 facts / 重建 tags / 批量改 pending）之前先拍快照，
    # 用 sqlite3 的 backup API（原子、不会拿到写了一半的页），保留最近 KB_BACKUP_KEEP 份。

    def _backup_kb(self, reason: str = "auto") -> str | None:
        """破坏性写入前的快照。返回备份路径，被节流或失败时返回 None。"""
        now = time.time()
        if now - getattr(self, "_last_backup_at", 0.0) < KB_BACKUP_MIN_INTERVAL:
            return None
        backup_dir = os.path.join(os.path.dirname(self._kb_path), "kb_backups")
        try:
            os.makedirs(backup_dir, exist_ok=True)
            stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now))
            dest = os.path.join(backup_dir, f"kb-{stamp}-{reason}.sqlite")
            src = sqlite3.connect(self._kb_path)
            dst = sqlite3.connect(dest)
            try:
                src.backup(dst)
            finally:
                dst.close()
                src.close()
            self._last_backup_at = now
            self._prune_kb_backups(backup_dir)
            logger.info("[kb] 已备份 %s", os.path.basename(dest))
            return dest
        except Exception as exc:  # 备份失败不能拖垮主流程，但必须留痕
            logger.warning("[kb] 备份失败（%s）：%s", reason, exc)
            return None


    def _prune_kb_backups(self, backup_dir: str) -> None:
        """只留最近 KB_BACKUP_KEEP 份，按修改时间淘汰。"""
        try:
            files = [
                os.path.join(backup_dir, name)
                for name in os.listdir(backup_dir)
                if name.startswith("kb-") and name.endswith(".sqlite")
            ]
        except OSError:
            return
        files.sort(key=lambda p: os.path.getmtime(p))
        for old in files[: max(0, len(files) - KB_BACKUP_KEEP)]:
            try:
                os.remove(old)
            except OSError:
                pass


    # ---------------- 静态库 ----------------

    def available(self) -> bool:
        return os.path.isfile(self.seer_path)


    def _q(self, sql: str, args: tuple = ()) -> list[tuple]:
        """每次查询临时开只读连接；遇到 locked/busy 短暂重试，失败返回空。"""
        if not os.path.isfile(self.seer_path):
            return []
        for attempt in range(3):
            con = None
            try:
                con = sqlite3.connect(
                    f"file:{self.seer_path}?mode=ro", uri=True, timeout=3
                )
                return con.execute(sql, args).fetchall()
            except sqlite3.OperationalError as exc:
                if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                    time.sleep(0.15 * (attempt + 1))
                    continue
                return []
            except sqlite3.Error:
                return []
            finally:
                if con is not None:
                    con.close()
        return []


    # ---------------- 魂印：手册 effectIcon 优先，SeerAPI 兜底 ----------------
    def _open_manual(self, name: str):
        """打开 manual_db/<name>.db（只读）。"""
        cands = []
        try:
            base = os.path.dirname(os.path.abspath(getattr(self, "_kb_path", "") or ""))
            cands.append(os.path.join(base, "manual_db", f"{name}.db"))
        except Exception:
            pass
        for c in cands:
            if c and os.path.isfile(c):
                try:
                    return sqlite3.connect(f"file:{c}?mode=ro", uri=True)
                except Exception:
                    continue
        return None


    def _open_seer_raw(self):
        """打开 seerapi.sqlite（只读），文件被覆盖时不长期持有。"""
        cands = [getattr(self, "seer_path", "") or ""]
        try:
            base = os.path.dirname(os.path.abspath(getattr(self, "_kb_path", "") or ""))
            cands.append(os.path.join(base, "..", "astrbot_plugin_seer_info", "seerapi.sqlite"))
        except Exception:
            pass
        cands.append(
        )
        for c in cands:
            if not c:
                continue
            path = os.path.abspath(c)
            if os.path.isfile(path):
                try:
                    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)
                except Exception:
                    continue
        return None


    def close(self) -> None:
        self._kb.close()


