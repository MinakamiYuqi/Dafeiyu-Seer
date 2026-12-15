# -*- coding: utf-8 -*-
"""Movesets, facts remember/recall/delete, docs search, and chat pet detection."""
from __future__ import annotations

import ast
import json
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
_CJK_SPAN_RE = re.compile(r"[\u4e00-\u9fff]+")
_ASCII_TOK_RE = re.compile(r"[a-zA-Z0-9_]{2,}")


def _cjk_tokens(text: str) -> str:
    """把中文切成 2-gram + 英文数字词，让 SQLite FTS5 unicode61 原生支持 2 字中文精准检索。"""
    s = str(text or "")
    toks: list[str] = []
    for span in _CJK_SPAN_RE.findall(s):
        n = len(span)
        if n == 1:
            toks.append(span)
        else:
            for i in range(n - 1):
                toks.append(span[i : i + 2])
    for w in _ASCII_TOK_RE.findall(s.lower()):
        toks.append(w)
    return " ".join(toks)


class FactsKBMixin:
    # ---------------- 定型配招 ----------------

    def set_moveset(self, pet_id: int, skills: list[str], note: str = "", detail: str = "") -> None:
        import json as _json
        self._backup_kb("set-moveset")
        self._kb.execute(
            """insert into movesets(pet_id, skills, note, detail, updated_at) values(?,?,?,?,?)
               on conflict(pet_id) do update set skills=excluded.skills,
                 note=excluded.note, detail=excluded.detail, updated_at=excluded.updated_at""",
            (pet_id, _json.dumps(skills, ensure_ascii=False), note, detail, time.time()),
        )
        self._kb.commit()


    def get_moveset_detail(self, pet_id: int) -> str:
        row = self._kb.execute("select detail from movesets where pet_id=?", (pet_id,)).fetchone()
        return (row[0] or "") if row else ""


    def get_moveset(self, pet_id: int) -> list[str]:
        import json as _json
        row = self._kb.execute("select skills from movesets where pet_id=?", (pet_id,)).fetchone()
        if not row:
            return []
        try:
            return _json.loads(row[0])
        except Exception:
            return []


    def clear_moveset(self, pet_id: int) -> bool:
        self._backup_kb("clear-moveset")
        cur = self._kb.execute("delete from movesets where pet_id=?", (pet_id,))
        self._kb.commit()
        return cur.rowcount > 0


    # ---------------- 问答记忆 ----------------

    def remember(self, topic: str, content: str, source: str = "chat") -> None:
        """写入/覆盖一条 facts。

        ★ 2026-11-10 上限 600 → 1200（鱼片定的）。
          原因：`content[:600]` 是**静默截断**——切掉的内容永久丢失，
          库里存的跟完整条目长得一模一样，读取方（bot）无从察觉。
          实测 667 字进去只剩 600 字，尾部的关键结论直接消失且无任何标记。
          现在的处理：
            · ≤1200 → 原样写入
            · >1200  → 截断，但【在结尾留标记】并打 warning，
                       让读取方知道这条不完整、该去问人
        """
        topic = (topic or "").strip()[:60]
        raw = (content or "").strip()
        LIMIT = 1200
        if len(raw) > LIMIT:
            logger.warning(
                "[facts] 主题 %r 正文 %d 字，超过上限 %d，已截断",
                topic, len(raw), LIMIT,
            )
            raw = raw[:LIMIT] + f"…（原文 {len(raw)} 字，已截断）"
        content = raw
        if not topic or not content:
            return
        self._backup_kb("remember")
        self._kb.execute(
            """insert into facts(topic, content, source, updated_at) values(?,?,?,?)
               on conflict(topic) do update set content=excluded.content,
                 source=excluded.source, updated_at=excluded.updated_at""",
            (topic, content, source, time.time()),
        )
        self._fts_upsert(topic, content)
        self._kb.commit()
        self._schedule_semantic_update(topic, content)

    def _schedule_semantic_update(self, topic: str, content: str) -> None:
        """facts 写入后后台增量刷新语义缓存（bge-m3）。

        - 语义缓存文件不存在（没跑过 tools/rebuild_facts_embeddings.py）→ 直接跳过，保持 FTS 降级
        - Ollama 离线 / 超时 → 后台线程静默失败，不影响写入与后续查询
        - 不在这里阻塞主线程：embed 走后台 daemon 线程，写文件由 FactSemanticIndex 的写锁 + 原子替换兜底
        """
        cache_path = os.path.join(os.path.dirname(self._kb_path), "facts_vec_cache.json")
        if not os.path.isfile(cache_path):
            return

        def _run() -> None:
            try:
                try:
                    from .semantic_recall import FactSemanticIndex
                except ImportError:
                    from kb_core.semantic_recall import FactSemanticIndex
                idx = FactSemanticIndex(cache_path)
                res = idx.update_row(topic, content)
                if not res.get("ok"):
                    logger.debug("[facts] 语义缓存增量更新跳过：%s", res.get("reason"))
            except Exception as exc:  # noqa: BLE001
                logger.debug("[facts] 语义缓存增量更新失败: %s", exc)

        try:
            threading.Thread(target=_run, name="seer-facts-vec-update", daemon=True).start()
        except Exception as exc:  # noqa: BLE001
            logger.debug("[facts] 语义缓存增量更新线程启动失败: %s", exc)


    def fact_exists_by_content(self, content_prefix: str) -> bool:
        """检查是否已有内容相似的 fact（用于写入前去重）。"""
        row = self._kb.execute(
            "select 1 from facts where content like ? limit 1",
            (f"%{content_prefix}%",),
        ).fetchone()
        return row is not None


    def recall(self, topic: str, limit: int = 5) -> list[tuple[str, str]]:
        """按关键词召回 facts。

        ★ 2026-11-08 修：原来只 `order by updated_at desc` —— 谁最近改过谁排第一。
          后果很具体：刚补过「空元行者·技能代指对照（定稿）」里"强化=告命诗途"，
          然后群里问「灵巢强化位放什么」，recall("强化") 第一条就是空元那条，
          bot 会把空元的代称套到别的精灵上。

          现在改成**两段排序**：
            ① topic 里含关键词的优先（问「空元」才把空元条目顶上来）
            ② 同档内再按 updated_at 倒序（新知识优先）
          纯在 content 里出现的（比如通用词命中某条正文）排到后面。
        """
        topic = (topic or "").strip()
        if not topic:
            return []
        like = f"%{topic}%"
        rows = self._kb.execute(
            "select topic, content from facts where topic like ? or content like ? "
            "order by (case when topic like ? then 0 else 1 end), updated_at desc "
            "limit ?",
            (like, like, like, limit),
        ).fetchall()
        return [(r[0], r[1]) for r in rows]


    # ---------------- 学习状态 ----------------

    def mark_seen(self, key: str, kind: str) -> int:
        now = time.time()
        row = self._kb.execute("select count from seen where key=?", (key,)).fetchone()
        if row:
            self._kb.execute("update seen set count=count+1, last_at=? where key=?", (now, key))
            n = row[0] + 1
        else:
            self._kb.execute(
                "insert into seen(key, kind, count, first_at, last_at) values(?,?,1,?,?)",
                (key, kind, now, now),
            )
            n = 1
        self._kb.commit()
        return n


    def get_summary(self, key: str) -> tuple[str, str] | None:
        row = self._kb.execute("select summary, src_hash from summaries where key=?", (key,)).fetchone()
        return (row[0], row[1] or "") if row else None


    def put_summary(self, key: str, kind: str, src_hash: str, summary: str) -> None:
        self._kb.execute(
            """insert into summaries(key, kind, src_hash, summary, updated_at) values(?,?,?,?,?)
               on conflict(key) do update set src_hash=excluded.src_hash,
                 summary=excluded.summary, updated_at=excluded.updated_at""",
            (key, kind, src_hash, summary, time.time()),
        )
        self._kb.commit()


    def delete_summary(self, key: str) -> None:
        self._kb.execute("delete from summaries where key=?", (key,))
        self._kb.commit()


    def add_pending(self, key: str, question: str) -> None:
        self._kb.execute(
            """insert into pending(key, question, created_at, resolved) values(?,?,?,0)
               on conflict(key) do update set question=excluded.question, resolved=0""",
            (key, question, time.time()),
        )
        self._kb.commit()


    def list_pending(self, limit: int = 10) -> list[tuple[str, str]]:
        return self._kb.execute(
            "select key, question from pending where resolved=0 order by created_at desc limit ?", (limit,)
        ).fetchall()


    def resolve_pending(self, key: str) -> None:
        rows = self._kb.execute(
            "select key from pending where key like ? and resolved=0", (f"%{key}%",)
        ).fetchall()
        if len(rows) > 5:
            logger.info("[kb] resolve_pending('%s') 一次命中 %d 条待确认项", key, len(rows))
        self._backup_kb("resolve-pending")
        self._kb.execute("update pending set resolved=1 where key like ?", (f"%{key}%",))
        self._kb.commit()


    def delete_facts(self, keyword: str) -> list[str]:
        """按关键词删除已记录规则，返回被删的 topic 列表。

        2026-11-04 加护栏（四号鱼）：kb 是自建数据、没有第二份来源，LIKE 模糊删很容易误伤。
        关键词短于 DELETE_FACTS_MIN_KEYWORD 且命中超过 DELETE_FACTS_MAX_HITS 时拒绝执行，
        调用方应换成更精确的关键词。
        """
        kw = (keyword or "").strip()
        if not kw:
            return []
        rows = self._kb.execute(
            "select topic from facts where topic like ? or content like ?", (f"%{kw}%", f"%{kw}%")
        ).fetchall()
        topics = [r[0] for r in rows]
        if not topics:
            return []
        if len(kw) < DELETE_FACTS_MIN_KEYWORD and len(topics) > DELETE_FACTS_MAX_HITS:
            logger.warning(
                "[kb] delete_facts 拒绝执行：关键词 %r 太短且命中 %d 条（阈值 %d），命中示例：%s",
                kw,
                len(topics),
                DELETE_FACTS_MAX_HITS,
                "、".join(topics[:5]),
            )
            return []
        logger.info("[kb] delete_facts(%r) 将删除 %d 条：%s", kw, len(topics), "、".join(topics[:8]))
        self._backup_kb("delete-facts")
        self._kb.execute("delete from facts where topic like ? or content like ?", (f"%{kw}%", f"%{kw}%"))
        self._fts_delete_topics(topics)
        self._kb.commit()
        return topics


    # ────────────────────────────────────────────────────────────
    # 语义层：facts_view —— 玩家已确认规则的唯一判定源
    #
    # bot 的 seer_rules 除了搜 facts 还会附「解析节点清单」(rules.md)，
    # CLI 的 cmd_facts 只搜 facts —— 两边信息量不一样。
    # 现在两者都从这里取，CLI 可以选择不渲染 rules_text，但判定不会再分叉。
    # ────────────────────────────────────────────────────────────
    def facts_view(self, keyword: str = "", limit: int = 5) -> dict[str, Any]:
        """玩家已确认规则的语义层。

        判定字段：empty_hint（没搜到时的说明）、rules_text（解析节点清单原文）。
        """
        kw = str(keyword or "").strip()
        hits = self.facts_search(kw, limit) if kw else []
        view: dict = {
            "keyword": kw,
            "hits": [{"topic": t, "content": c} for t, c in (hits or [])],
            "empty_hint": None,
            "rules_text": "",
        }
        if kw and not view["hits"]:
            view["empty_hint"] = (
                f"没有匹配「{kw}」的 facts。"
                "提示：试试更短的关键词，或 seer.py topics 看全部主题。"
            )
        # 解析节点清单：插件根目录下的 rules.md
        import os as _os
        path = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), "rules.md")
        try:
            with open(path, encoding="utf-8") as f:
                view["rules_text"] = f.read()
        except OSError:
            view["rules_text"] = ""
        return view


    def fact_topics(self) -> list[str]:
        """返回 facts 里出现过的精灵/主题前缀（topic 第一个「·」之前的部分），按出现次数降序。"""
        try:
            rows = self._kb.execute(
                "select topic from facts"
            ).fetchall()
        except Exception:
            return []
        from collections import Counter
        c = Counter()
        for (topic,) in rows:
            t = str(topic or "")
            head = t.split("·")[0].strip()
            if head:
                c[head] += 1
        return [k for k, _ in c.most_common()]


    # ---------------- 专栏文档检索（doc_rules / doc_concepts / articles） ----------------
    def doc_rules_search(self, keyword: str, limit: int = 5) -> list[dict]:
        """在 doc_rules 里按条件/结论模糊检索，返回 [{title, condition, conclusion}]。"""
        kw = str(keyword or "").strip()
        if not kw:
            return []
        like = f"%{kw}%"
        try:
            rows = self._kb.execute(
                "select title, condition, conclusion from doc_rules "
                "where condition like ? or conclusion like ? or title like ? "
                "order by (case when title like ? then 0 else 1 end), id limit ?",
                (like, like, like, like, int(limit)),
            ).fetchall()
        except Exception:
            return []
        return [
            {"title": t or "", "condition": c or "", "conclusion": d or ""}
            for t, c, d in rows
        ]


    def doc_concepts_search(self, keyword: str, limit: int = 3) -> list[dict]:
        """在 doc_concepts 里按术语/定义模糊检索，返回 [{title, term, definition}]。"""
        kw = str(keyword or "").strip()
        if not kw:
            return []
        like = f"%{kw}%"
        try:
            rows = self._kb.execute(
                "select title, term, definition from doc_concepts "
                "where term like ? or definition like ? or title like ? "
                "order by (case when term = ? then 0 when term like ? then 1 else 2 end), id limit ?",
                (like, like, like, kw, like, int(limit)),
            ).fetchall()
        except Exception:
            return []
        return [
            {"title": t or "", "term": m or "", "definition": d or ""}
            for t, m, d in rows
        ]


    def doc_search(self, keyword: str, limit: int = 2) -> list[dict]:
        """在 articles 里按标题/正文模糊检索，返回 [{title, snippet}]。

        ★ 2026-11-08 修：原 SQL 写的是 `select title, content from articles`，
          但 articles 表的正文字段叫 **text**（title/url/words/text/fetched_at），
          没有 content 列 → OperationalError 被 except 吞掉 → 永远返回 []。
          表现是「专栏原文明明在库里，bot 却一篇都翻不到」，而且不报错。
          字段名以 `pragma table_info(articles)` 为准，别再凭印象写。
        """
        kw = str(keyword or "").strip()
        if not kw:
            return []
        like = f"%{kw}%"
        try:
            rows = self._kb.execute(
                "select title, text from articles where title like ? or text like ? limit ?",
                (like, like, int(limit)),
            ).fetchall()
        except Exception as exc:  # noqa: BLE001
            logger.debug("[kb] articles 检索失败：%s", exc)
            return []
        out = []
        for t, c in rows:
            text = str(c or "")
            pos = text.find(kw)
            snippet = text[max(0, pos - 60) : pos + 160] if pos >= 0 else text[:200]
            out.append({"title": t or "", "snippet": snippet})
        return out


    # ---------------- 按聊天原文召回 facts（跨会话通用） ----------------

    # 常见同音/形近错字 → 正确精灵名（玩家打错也能召回）
    TYPO_MAP = {
        "龙啖": "龙琰", "龙淡": "龙琰", "龙炎": "龙琰",
        "柯尔霍得": "柯尔霍德", "空元行着": "空元行者",
        "帝皇之玉": "帝皇之御", "帝皇之越": "帝皇之钺",
        "詹刀": "战刀", "詹螳螂": "战螳螂",
    }


    # 战刀/龙琰这类技能常用单字代称，允许单字参与召回
    _ONE_CHAR_SKILLS = {"饕", "染", "醒", "惘", "临", "枷", "葬", "损", "逝"}


    # 低频概念词：即使主题和原话没有任何字面重合，也允许它把主题「捞」出来。
    # 只放库里出现次数少的词（每个词命中的主题数 ≤ 10），
    # 像「魂印」「判定」这种高频词不能放进来，否则一次查询会把半张表都拉出来。
    _SEED_KEYWORDS = (
        "先制", "时点", "未触发", "秒杀", "反弹", "属性伤害",
        "粉伤", "真伤", "固伤", "红伤", "减伤", "增伤",
    )


    # 召回加词：原话里出现、且该条 fact 的 topic/正文也出现时给分。
    # 存在的理由：facts 的打分原本只看 topic 的分段，正文里的机制词不计分，
    # 于是同分时退回「按 updated_at 倒序」，新写入的 fact 会把真正相关的挤掉
    # （实测 10 个真实提问只召回 3 个，失败时永远返回最新那 3 条）。
    # 这里只放「足够具体、不会一次捞半张表」的机制词。
    _RECALL_KEYWORDS = (
        "被控", "免控", "回血", "回满", "月亮", "盔", "消逝", "阵亡", "存活",
        "逆命", "荒古", "衍化", "臣服", "暴击", "必暴", "连击", "先制",
        "宝石", "刻印", "配招", "摆位", "魂印", "第五", "大招",
        "固定伤害", "百分比伤害", "真实伤害", "属性伤害", "能力等级",
        "视为", "无视", "反噬", "致命一击", "体力上限",
        "瞬杀", "秒杀", "古王", "古龙", "合体", "进化", "同名", "实体",
        # 具体装备/通道词：能定位到规则，又不会一次捞半张表
        "护盾", "护罩", "抗性", "属性技能", "回合盔", "转化", "掉命", "炸盾",
        "分层", "提炼",
        # 计算纪律相关：问「怎么算/能不能手推」时要能落到纪律条目上
        "手推", "反推", "实算", "脚本", "斩杀线", "阈值",
        # 碎片机制的俗称：玩家常只说机制名（尸骸/咒骸），不带精灵名
        "尸骸", "咒骸", "魂契", "攒镜", "弥沦",
    )


    CHAT_ALIASES = {
        "表哥": ("帝皇之钺", "帝皇之戎"),
        "表姐": ("帝皇之御", "帝皇之戎"),
        "表哥形态": ("帝皇之钺", "帝皇之戎"),
        "表姐形态": ("帝皇之御", "帝皇之戎"),
    }


    def _cached_pet_rows(self) -> tuple[list[tuple[int, str]], dict[int, str]]:
        """Mtime-invalidated in-memory cache of `pet(id, name)` to avoid scanning 5k rows per chat msg."""
        try:
            mt = os.path.getmtime(self.seer_path) if self.seer_path else 0.0
        except OSError:
            mt = 0.0
        cached = getattr(self, "_pet_rows_cache", None)
        if cached is not None and cached[0] == mt and mt > 0.0:
            return cached[1], cached[2]
        rows = [(int(pid), nm) for pid, nm in self._q("select id, name from pet") if nm]
        name_by_id = {pid: nm for pid, nm in rows}
        self._pet_rows_cache = (mt, rows, name_by_id)
        return rows, name_by_id


    # ---------------- 原话里识别精灵（用于自动附卡片） ----------------
    def pets_in_text(self, text: str, limit: int = 2, min_len: int = 2) -> list[tuple[int, str]]:
        """在玩家原话里找出现的精灵名（长的优先，避免「星礼」吃掉「霞冠·星礼」）。

        除库里全名外，也认 pet_alias 里玩家确认过的俗称（战刀/光惩/表哥…），
        并按 TYPO_MAP 先纠一次错（龙啖/龙淡 → 龙琰）。
        """
        msg = str(text or "")[:400]
        if not msg:
            return []
        msg = self._apply_typo(msg)
        try:
            rows, name_by_id = self._cached_pet_rows()
        except Exception:
            return []
        scored: list[tuple[int, int, str, str]] = []
        for pid, nm in rows:
            if not nm:
                continue
            if len(nm) >= min_len and nm in msg:
                scored.append((len(nm), int(pid), nm, nm))
                continue
            # 名字头部（「战之狂热·英卡洛斯」→「战之狂热」）也算提到这只精灵，
            # 玩家常说简称而不带形态后缀
            head = nm.split("·")[0].strip()
            if len(head) >= 3 and head in msg:
                scored.append((len(head), int(pid), nm, head))
        try:
            aliases = self._kb.execute("select alias, pet_id from pet_alias").fetchall()
        except Exception:
            aliases = []
        for alias, pid in aliases:
            alias = str(alias or "")
            if len(alias) < min_len or alias not in msg:
                continue
            # 纯数字别名（如「48」=冰王）要求数字边界：
            # 「148攻」「480防」里的 48 不算提到该精灵，否则会污染伤害计算参数。
            if alias.isdigit():
                _pos = 0
                _ok = False
                while True:
                    _i = msg.find(alias, _pos)
                    if _i < 0:
                        break
                    _before = msg[_i - 1] if _i > 0 else ""
                    _after = msg[_i + len(alias)] if _i + len(alias) < len(msg) else ""
                    if not _before.isdigit() and not _after.isdigit():
                        _ok = True
                        break
                    _pos = _i + 1
                if not _ok:
                    continue
            try:
                pid = int(pid)
            except Exception:
                continue
            nm = name_by_id.get(pid)
            if nm:
                scored.append((len(alias), pid, nm, alias))
        scored.sort(key=lambda x: (-x[0], msg.find(x[3])))
        out: list[tuple[int, str]] = []
        seen_ids: set[int] = set()
        used_names: list[str] = []
        used_tokens: list[str] = []
        for _, pid, nm, token in scored:
            if pid in seen_ids:
                continue
            if any(nm in u for u in used_names):
                continue
            # 「螳螂」只出现在更长的「战螳螂」里面时不再单独出一张卡；
            # 但「螳螂和战螳螂谁强」这种明确并列的，挖掉长词后还剩就在这里保留。
            rest = msg
            for t in used_tokens:
                rest = rest.replace(t, "\u0000")
            if token not in rest:
                continue
            out.append((pid, nm))
            seen_ids.add(pid)
            used_names.append(nm)
            used_tokens.append(token)
            if len(out) >= limit:
                break
        return out


    def pet_card(self, pet_id: int) -> str:
        """一段精简卡片：属性 / 种族值 / 魂印首句 / 技能名，供注入上下文。"""
        c = {"atk": "攻击", "def": "防御", "sp_atk": "特攻", "sp_def": "特防", "spd": "速度", "hp": "体力"}
        both = self.pet_stats_both(pet_id)
        stats = both.get("awakened") or both.get("base") or {}
        parts = [f"属性：{self.pet_type(pet_id) or '未知'}"]
        if stats:
            parts.append("种族值：" + "　".join(f"{c[k]} {stats.get(k)}" for k in c))
        try:
            forms = self.pet_soulmark_forms(pet_id)
        except Exception:
            forms = []
        if forms:
            f = forms[0]
            parts.append(f"魂印（{f.get('form')}）：{str(f.get('desc'))[:150]}")
        try:
            g = self.pet_skills_grouped(pet_id)
            names = [x["name"] for x in (
            g["fifth_new"] + g["fifth_old"] + g["new_skills"]
            + g.get("lv0", []) + g["legacy"])][:10]
        except Exception:
            names = []
        if names:
            parts.append("技能名：" + "、".join(names))
        return "｜".join(parts)


    def facts_search(self, keyword: str, limit: int = 5) -> list[tuple[str, str]]:
        """按关键词搜 facts（主题+正文），支持多个词，按命中数排序。"""
        kw = str(keyword or "").strip()
        if not kw:
            return []
        parts = [x for x in re.split(r"[\s，,、/；;|]+", kw) if len(x) >= 1]
        if not parts:
            return []
        try:
            rows = self._kb.execute(
                "select topic, content from facts order by updated_at desc"
            ).fetchall()
        except Exception:
            return []
        scored = []
        for topic, content in rows:
            t, c = str(topic or ""), str(content or "")
            hit = 0
            for w in parts:
                if t.startswith(w):
                    hit += 8
                elif w in t:
                    hit += 3
                if w in c:
                    hit += 1
            if hit:
                scored.append((hit, t, c))
        # 分高优先；同分时主题更短（多为「定义」类）优先
        scored.sort(key=lambda x: (-x[0], len(x[1])))
        return [(t, c) for _, t, c in scored[: int(limit)]]


    # 「私聊确认·」开头的是偏好/流程记录（例如「说话别太正式」），不是赛尔知识。
    # 2026-11-17：它们以前也参与召回，闲聊一句就被当赛尔规则注入。
    _CHAT_FACT_EXCLUDE = ("私聊确认·",)


    def facts_for_chat(self, msg: str, limit: int = 6,
                       min_score: int = 2, *,
                       context_pets: list[tuple[int, str]] | None = None) -> list[tuple[str, str]]:
        """从玩家这句话里召回相关已确认规则（实体/别名 + FTS5 二元分词 + 上下文精灵继承）。

        topic 的任意「·」分段出现在原话里就算命中；别名（表哥/表姐等）额外扩展到对应精灵。
        min_score：通过线。默认 2（宽松）；调用方判断「非赛尔话题」时应该传 6 之类的强证据线。
        """
        text = str(msg or "")[:400]
        if not text:
            return []
        text = self._apply_typo(text)
        try:
            rows = self._kb.execute(
                "select topic, content from facts order by updated_at desc"
            ).fetchall()
        except Exception:
            return []
        # 偏好/流程类不参与赛尔规则召回（它们不是知识，注入只会占字数）
        rows = [(t, c) for t, c in rows
                if not any(str(t or '').startswith(x) for x in self._CHAT_FACT_EXCLUDE)]

        keys = set()
        for alias, targets in self.CHAT_ALIASES.items():
            if alias in text:
                keys.add(alias)
                keys.update(targets)
        # 原话里提到的精灵（认俗称/错字/名字头部），用于把「战刀·…」这类主题
        # 和玩家嘴里的「战之狂热」「战螳螂」对上——靠精灵身份而不是字面巧合。
        pet_prefixes: set[str] = set()
        try:
            hit_pets = self.pets_in_text(text, limit=4)
        except Exception:
            hit_pets = []
        if not hit_pets and context_pets:
            hit_pets = list(context_pets[:2])
        for pid, pname in hit_pets:
            pet_prefixes.add(pname)
            pet_prefixes.add(str(pname).split("·")[0])
            try:
                pet_prefixes.update(self.alias_of(pid) or [])
            except Exception:
                pass
        # FTS5 二元分词候选加权（仅在规则索引就绪且问句有效时加速召回）
        fts_bonus = self._fts_boost_for_chat(text, limit=12)
        # 可选本地语义索引加权（仅在已判定赛尔话题 min_score<=2 时启用，绝不拖慢日常闲聊）
        sem_bonus = self._semantic_boost_for_chat(text, top_k=5) if int(min_score) <= 2 else {}
        scored = []
        for topic, content in rows:
            t = str(topic or "")
            segs = [x.strip() for x in re.split(r"[·、与和（）()：:\-—/ ]+", t) if x.strip()]
            hit = 0
            for seg in segs:
                if (len(seg) >= 2 or seg in self._ONE_CHAR_SKILLS) and seg in text:
                    hit += 2
                for k in keys:
                    if k and k in seg:
                        hit += 3
            for k in keys:
                if k and k not in t and k in str(content or ""):
                    hit += 1
            # 精灵身份匹配：topic 以该精灵的正式名/俗称开头时强加分。
            # 原代码算了 pet_prefixes 却没参与打分，导致玩家说「战之狂热」
            # 召不回「战刀·…」这类用俗称命名的规则。
            # 权重高于机制词：知识库变厚后，通用机制词（如「护盾」「增伤」）
            # 会把具体精灵的规则挤出前几名——身份命中比词面命中更可靠。
            if pet_prefixes:
                for pf in pet_prefixes:
                    if pf and (t.startswith(pf) or any(seg.startswith(pf) for seg in segs)):
                        hit += 7
                        break
            # 机制词命中：原话里有、topic 也有的优先，只有正文有的给低分。
            # 这一层是为了让「topic 不含用户问法、但正文讲到了」的规则也能被捞出来。
            # 词越长越具体，加权越高（「属性伤害」比「抗性」更能定位到规则），
            # 避免「属性伤害过不过抗性」这种双词提问被泛化的「抗性」条目挤掉。
            ctext = str(content or "")
            for kw in self._RECALL_KEYWORDS:
                if kw in text:
                    w = 4 if len(kw) >= 4 else 3
                    if kw in t:
                        hit += w
                    elif kw in ctext:
                        hit += w - 1
            # 近似字兜底：等长窗口差一个字（如 龙啖≈龙琰）。
            # 只对 3 字以上的词启用——中文两字词差一字基本是反义词
            # （属性/抗性、增伤/减伤、护盾/护罩、固伤/真伤），2 字放开会制造大量假阳性。
            if not hit:
                for seg in segs:
                    L = len(seg)
                    if L < 3:
                        continue
                    for i in range(0, max(0, len(text) - L + 1)):
                        win = text[i : i + L]
                        if win == seg:
                            continue
                        if sum(1 for a, b in zip(win, seg) if a != b) == 1:
                            hit += 2
                            break
                    if hit:
                        break
            # 主题与玩家问法的字面重合（3 字滑窗），解决「未触发的定义」这种问法
            if not hit and len(t) >= 3:
                grams = {t[i : i + 3] for i in range(len(t) - 2)}
                g_hit = sum(1 for g in grams if g in text)
                if g_hit:
                    hit += min(g_hit * 2, 6)
            # 关键词加权：原文提到的技能词（染/醒/古咒…）出现在主题里 → 优先。
            # 这些词高频，必须有其他命中才加权，否则会冲爆结果。
            if hit:
                for kw in ("染", "醒", "古咒", "枷", "魂印", "抗性", "克制",
                           "保底", "护盾", "护罩", "第五", "翻倍", "锁切",
                           "掉命", "掉命斩", "圣战祝福", "280", "战刀", "饕", "血色"):
                    if kw in text and kw in t:
                        hit += 3
            # 概念词种子：低频概念词即使没有任何字面重合，也能把主题捞出来。
            # 解决「先制等级怎么结算」召不回「先制结算-告命修正」这类换词就失联的问题。
            if not hit:
                for kw in self._SEED_KEYWORDS:
                    if kw in text and kw in t:
                        hit += 3
            # 精灵身份兜底：主题讲的就是原话里那只精灵（俗称也算），
            # 但只用主题首段比对，避免同精灵的十几条一起炸出来；
            # 再用正文里的概念词把「这一只的哪条」排出来。
            if not hit:
                head = segs[0] if segs else ""
                if head and head in pet_prefixes:
                    ctext = str(content or "")
                    extra = sum(
                        1 for kw in self._SEED_KEYWORDS + (
                            "护盾", "护罩", "抗性", "克制", "保底", "第五",
                            "魂印", "掉命", "圣战祝福", "饕", "血色",
                        )
                        if kw in text and kw in ctext
                    )
                    hit += 2 + min(extra, 3)
            # FTS5 / 语义加权：仅对强证据（>=2）或已有命中的条目补分，避免非赛尔短句误报
            _fb = fts_bonus.get(t, 0)
            if _fb and (hit > 0 or _fb >= 3):
                hit += _fb
            _sb = sem_bonus.get(t, 0)
            if _sb:
                hit += _sb
            if hit >= int(min_score):
                scored.append((hit, t, str(content or "")))
        if not scored:
            return []
        scored.sort(key=lambda x: -x[0])
        return [(t, c) for _, t, c in scored[: int(limit)]]


    def facts_for_pet(self, pet_name: str, limit: int = 6) -> list[tuple[str, str]]:
        """取与某只精灵相关的已确认规则（支持简称：空元行者 → 空元）。

        tier 判定在 Python 里做：只有 topic 以该名字开头、或某个「·」分段以它开头，
        才算「这只精灵的规则」；仅正文提到的降级为「提及」，最多带 1 条。
        """
        name = (pet_name or "").strip()
        if not name:
            return []
        # 别名只取「完整名 + 3 字简称」，**不要 2 字前缀**：
        # 「圣光灵神SP」截成「圣光」会把「圣光莫妮卡」的规则全认领过来（实测串味）。
        # 3 字仍保留，是为了「空元行者 → 空元」这种真简称能用；
        # 而「圣光灵」不会误中「圣光莫妮卡」。
        aliases = [name]
        if len(name) >= 4:
            aliases.append(name[:3])
        aliases = [a for a in dict.fromkeys(aliases) if a]

        conds, args = [], []
        for a in aliases:
            conds.append("(topic like ? or content like ?)")
            args += [f"%{a}%", f"%{a}%"]
        rows = self._kb.execute(
            f"select topic, content from facts where {' or '.join(conds)} order by updated_at desc",
            tuple(args),
        ).fetchall()

        def owned(topic: str) -> bool:
            t = str(topic or "")
            for seg in [t] + t.split("·"):
                for a in aliases:
                    if seg.startswith(a):
                        return True
            return False

        primary = [(t, c) for t, c in rows if owned(t)]
        others = [(t, c) for t, c in rows if not owned(t)]
        out = primary[:limit]
        if others and len(out) < limit:
            t, c = others[0]
            out.append((f"〔提及·不是本条规则的主体〕{t}", c))
        return out


    def _facts_search_legacy(self, keywords: list[str], limit: int = 8) -> list[tuple[str, str]]:
        """按多个关键词（精灵名、技能名、机制词）联合搜已确认规则。"""
        words = [w.strip() for w in keywords if w and w.strip()]
        if not words:
            return []
        conds = []
        args: list[str] = []
        for w in words:
            conds.append("(topic like ? or content like ?)")
            args.extend([f"%{w}%", f"%{w}%"])
        sql = (
            "select topic, content from facts where " + " or ".join(conds)
            + " order by updated_at desc limit ?"
        )
        args.append(str(limit))
        rows = self._kb.execute(sql, tuple(args)).fetchall()
        seen, out = set(), []
        for t, c in rows:
            if t in seen:
                continue
            seen.add(t)
            out.append((t, c))
        return out


    def resolve_pending_by_pet(self, pet_name: str) -> int:
        name = (pet_name or "").strip()
        if not name:
            return 0
        cur = self._kb.execute(
            "update pending set resolved=1 where resolved=0 and key like ?", (f"%{name}%",)
        )
        self._kb.commit()
        return cur.rowcount


    def fact_count(self) -> int:
        return self._kb.execute("select count(*) from facts").fetchone()[0]

    # ---------------- FTS5 二元分词索引 & 可选语义召回 ----------------

    def _ensure_facts_fts(self) -> None:
        """创建并按需同步 facts_fts 虚拟表（CJK 2-gram + unicode61）。"""
        self._kb.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS facts_fts USING fts5("
            "topic UNINDEXED, topic_tok, content_tok, tokenize='unicode61')"
        )
        n_facts = self._kb.execute("SELECT count(*) FROM facts").fetchone()[0]
        n_fts = self._kb.execute("SELECT count(*) FROM facts_fts").fetchone()[0]
        if n_fts != n_facts:
            self.sync_facts_fts()
        self._fts_ready = True

    def sync_facts_fts(self) -> int:
        """全量重建 facts_fts 索引（~30ms / 1500 条）。"""
        rows = self._kb.execute("SELECT topic, content FROM facts").fetchall()
        self._kb.execute("DELETE FROM facts_fts")
        batch = [(t, _cjk_tokens(t), _cjk_tokens(str(c or "")[:1500])) for t, c in rows]
        if batch:
            self._kb.executemany(
                "INSERT INTO facts_fts(topic, topic_tok, content_tok) VALUES(?,?,?)",
                batch,
            )
        self._kb.commit()
        self._fts_ready = True
        return len(batch)

    def _fts_upsert(self, topic: str, content: str) -> None:
        if not getattr(self, "_fts_ready", False):
            return
        try:
            self._kb.execute("DELETE FROM facts_fts WHERE topic=?", (topic,))
            self._kb.execute(
                "INSERT INTO facts_fts(topic, topic_tok, content_tok) VALUES(?,?,?)",
                (topic, _cjk_tokens(topic), _cjk_tokens(str(content or "")[:1500])),
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("[kb] facts_fts upsert 跳过: %s", exc)

    def _fts_delete_topics(self, topics: list[str]) -> None:
        if not getattr(self, "_fts_ready", False) or not topics:
            return
        try:
            self._kb.executemany("DELETE FROM facts_fts WHERE topic=?", [(t,) for t in topics])
        except Exception as exc:  # noqa: BLE001
            logger.debug("[kb] facts_fts delete 跳过: %s", exc)

    def _fts_boost_for_chat(self, text: str, limit: int = 12) -> dict[str, int]:
        """用 FTS5 CJK 二元分词捞出高相关候选并给出小幅加权分（1~3）。"""
        if not getattr(self, "_fts_ready", False):
            return {}
        toks = list(dict.fromkeys(_cjk_tokens(text).split()))
        if len(toks) < 2:
            return {}
        # 最多取 12 个去重 token，避免极长句子构造过长 MATCH 表达式
        q = " OR ".join(f'"{t}"' for t in toks[:12] if '"' not in t)
        if not q:
            return {}
        try:
            rows = self._kb.execute(
                "SELECT topic, bm25(facts_fts, 0.0, 2.5, 1.0) AS r "
                "FROM facts_fts WHERE facts_fts MATCH ? ORDER BY r LIMIT ?",
                (q, int(limit)),
            ).fetchall()
        except Exception:
            return {}
        if not rows:
            return {}
        out: dict[str, int] = {}
        # bm25 返回负值（越负越相关），按排位 + 强度给 1~3 分
        for idx, (topic, score) in enumerate(rows):
            if score is None:
                continue
            s = float(score)
            if idx < 2 and s <= -8.0:
                out[topic] = 3
            elif idx < 5 and s <= -4.5:
                out[topic] = 2
            elif s <= -2.5:
                out[topic] = 1
        return out

    def _semantic_boost_for_chat(self, text: str, top_k: int = 5) -> dict[str, int]:
        """可选本地语义缓存召回（未建缓存或 Ollama 离线时 0ms 空返回）。"""
        idx = getattr(self, "_sem_index", None)
        if idx is None:
            try:
                from .semantic_recall import FactSemanticIndex
            except ImportError:
                try:
                    from kb_core.semantic_recall import FactSemanticIndex
                except ImportError:
                    return {}
            cache_path = os.path.join(os.path.dirname(self._kb_path), "facts_vec_cache.json")
            idx = FactSemanticIndex(cache_path)
            self._sem_index = idx
        hits = idx.search(text, top_k=top_k, min_sim=0.62)
        return {t: (3 if sim >= 0.72 else 2) for t, sim in hits}

    # ---------------- 数据化触发规则表（trigger_rules） ----------------

    def _seed_default_trigger_rules(self) -> None:
        """把默认特例规则以 INSERT OR IGNORE 写入 trigger_rules（不覆盖人工编辑）。"""
        try:
            from ..prompts.seer_rules import DEFAULT_TRIGGER_RULES
        except Exception:
            try:
                from prompts.seer_rules import DEFAULT_TRIGGER_RULES
            except Exception:
                return
        now = time.time()
        for r in DEFAULT_TRIGGER_RULES:
            self._kb.execute(
                """INSERT OR IGNORE INTO trigger_rules
                   (slug, title, keywords, require_any, exclude_any, intent, priority, content, enabled, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?)""",
                (
                    r["slug"],
                    r["title"],
                    r["keywords"],
                    r.get("require_any", ""),
                    r.get("exclude_any", ""),
                    r.get("intent", ""),
                    int(r.get("priority", 50)),
                    r["content"],
                    now,
                ),
            )
        self._kb.commit()
        self._trigger_rules_cache = None

    def list_trigger_rules(self, *, only_enabled: bool = False) -> list[dict[str, Any]]:
        sql = (
            "SELECT slug, title, keywords, require_any, exclude_any, intent, priority, content, enabled "
            "FROM trigger_rules "
            + ("WHERE enabled=1 " if only_enabled else "")
            + "ORDER BY priority DESC, slug ASC"
        )
        rows = self._kb.execute(sql).fetchall()
        return [
            {
                "slug": r[0],
                "title": r[1],
                "keywords": r[2],
                "require_any": r[3],
                "exclude_any": r[4],
                "intent": r[5],
                "priority": int(r[6] or 0),
                "content": r[7],
                "enabled": bool(r[8]),
            }
            for r in rows
        ]

    def upsert_trigger_rule(
        self,
        slug: str,
        title: str,
        keywords: str,
        content: str,
        *,
        require_any: str = "",
        exclude_any: str = "",
        intent: str = "",
        priority: int = 50,
        enabled: bool = True,
    ) -> None:
        """新增或更新一条数据化注入触发规则（热生效，无需改代码）。"""
        self._kb.execute(
            """INSERT INTO trigger_rules
               (slug, title, keywords, require_any, exclude_any, intent, priority, content, enabled, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(slug) DO UPDATE SET
                 title=excluded.title,
                 keywords=excluded.keywords,
                 require_any=excluded.require_any,
                 exclude_any=excluded.exclude_any,
                 intent=excluded.intent,
                 priority=excluded.priority,
                 content=excluded.content,
                 enabled=excluded.enabled,
                 updated_at=excluded.updated_at""",
            (
                slug.strip(),
                title.strip(),
                keywords.strip(),
                require_any.strip(),
                exclude_any.strip(),
                intent.strip(),
                int(priority),
                content.strip(),
                1 if enabled else 0,
                time.time(),
            ),
        )
        self._kb.commit()
        self._trigger_rules_cache = None

    def set_trigger_rule_enabled(self, slug: str, enabled: bool) -> bool:
        cur = self._kb.execute(
            "UPDATE trigger_rules SET enabled=?, updated_at=? WHERE slug=?",
            (1 if enabled else 0, time.time(), slug.strip()),
        )
        self._kb.commit()
        self._trigger_rules_cache = None
        return cur.rowcount > 0

    def match_trigger_rules(self, msg: str, full_msg: str = "") -> list[str]:
        """从 kb.sqlite.trigger_rules 匹配命中的条件注入规则正文（带 30 秒缓存）。"""
        now = time.time()
        cached = getattr(self, "_trigger_rules_cache", None)
        if cached and now - cached[0] < 30.0:
            rules = cached[1]
        else:
            rules = self.list_trigger_rules(only_enabled=True)
            self._trigger_rules_cache = (now, rules)

        text = f"{msg}\n{full_msg}" if full_msg and full_msg != msg else str(msg or "")
        out: list[str] = []
        for rule in rules:
            kws = [k.strip() for k in rule["keywords"].split(",") if k.strip()]
            reqs = [k.strip() for k in rule["require_any"].split(",") if k.strip()]
            excs = [k.strip() for k in rule["exclude_any"].split(",") if k.strip()]
            if kws and not any(k in text for k in kws):
                continue
            if reqs and not any(k in text for k in reqs):
                continue
            if excs and any(k in text for k in excs):
                # 若只有纯数字弱关键词命中（例如 "48"）且出现排除词（如 "块钱"），判定为误触
                strong_kws = [k for k in kws if not k.isdigit()]
                if not any(k in text for k in strong_kws):
                    continue
            out.append(rule["content"])
        return out

    # ---------------- 轻量持久化状态（session_kv，带 TTL） ----------------

    def kv_set(self, ns: str, key: str, value: Any, *, ttl: float = 86400.0 * 7) -> None:
        now = time.time()
        exp = now + max(60.0, float(ttl))
        payload = json.dumps(value, ensure_ascii=False)
        self._kb.execute(
            """INSERT INTO session_kv(ns, k, v, expires_at, updated_at)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(ns, k) DO UPDATE SET
                 v=excluded.v, expires_at=excluded.expires_at, updated_at=excluded.updated_at""",
            (ns, str(key), payload, exp, now),
        )
        self._kb.commit()

    def kv_get(self, ns: str, key: str, default: Any = None) -> Any:
        row = self._kb.execute(
            "SELECT v, expires_at FROM session_kv WHERE ns=? AND k=?",
            (ns, str(key)),
        ).fetchone()
        if not row:
            return default
        raw, exp = row
        if exp and time.time() > float(exp):
            try:
                self._kb.execute("DELETE FROM session_kv WHERE ns=? AND k=?", (ns, str(key)))
                self._kb.commit()
            except Exception:
                pass
            return default
        try:
            return json.loads(raw)
        except Exception:
            return default

    def kv_delete(self, ns: str, key: str) -> None:
        self._kb.execute("DELETE FROM session_kv WHERE ns=? AND k=?", (ns, str(key)))
        self._kb.commit()


