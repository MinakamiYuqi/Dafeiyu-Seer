# -*- coding: utf-8 -*-
"""可选本地语义召回加速器（基于 Ollama bge-m3，零侵入、可静默降级）。

设计原则：
- 不阻塞主流程：仅在本地向量缓存文件（`facts_vec_cache.json` / `.npz`）已构建时，
  在召回阶段做纯内存余弦点积（< 2 ms）。
- 若未建索引、或本机未跑 Ollama、或请求超时，静默返回空列表，退回 FTS5 + 实体打分。
- 提供 `rebuild_embeddings(kb)` 给运维/CLI 离线或后台触发构建。
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import threading
import urllib.request
from typing import Any

logger = logging.getLogger(__name__)

OLLAMA_EMBED_URL = os.environ.get("SEER_OLLAMA_EMBED_URL", "http://127.0.0.1:11434/api/embed")
OLLAMA_EMBED_MODEL = os.environ.get("SEER_OLLAMA_EMBED_MODEL", "bge-m3")

# 全量重建与增量刷新共用一把进程内写锁：都走「写 .tmp → os.replace」，
# 防止后台线程和手动重建同时写同一个缓存文件。
_WRITE_LOCK = threading.Lock()


def _embed_texts(texts: list[str], *, timeout: float = 15.0) -> list[list[float]] | None:
    if not texts:
        return []
    payload = json.dumps({"model": OLLAMA_EMBED_MODEL, "input": texts}).encode("utf-8")
    req = urllib.request.Request(
        OLLAMA_EMBED_URL,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        embs = data.get("embeddings")
        if isinstance(embs, list) and len(embs) == len(texts):
            return embs
    except Exception as exc:  # noqa: BLE001
        logger.debug("[semantic_recall] Ollama embed 不可用: %s", exc)
    return None


def _norm(vec: list[float]) -> list[float]:
    s = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / s for v in vec]


def _dot(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


class FactSemanticIndex:
    """轻量 facts 语义索引：只加载已落盘的缓存，不自动阻塞构建。"""

    def __init__(self, cache_path: str) -> None:
        self.cache_path = cache_path
        self._loaded_mtime: float = -1.0
        self._topics: list[str] = []
        self._vecs: list[list[float]] = []

    def _maybe_load(self) -> bool:
        if not self.cache_path or not os.path.isfile(self.cache_path):
            return False
        try:
            mt = os.path.getmtime(self.cache_path)
            if mt == self._loaded_mtime and self._topics:
                return True
            with open(self.cache_path, encoding="utf-8") as fh:
                raw = json.load(fh)
            topics = raw.get("topics") or []
            vecs = raw.get("vecs") or []
            if len(topics) == len(vecs) and topics:
                self._topics = topics
                self._vecs = vecs
                self._loaded_mtime = mt
                return True
        except Exception as exc:  # noqa: BLE001
            logger.debug("[semantic_recall] 读取向量缓存失败: %s", exc)
        return False

    def search(self, query: str, *, top_k: int = 5, min_sim: float = 0.58) -> list[tuple[str, float]]:
        if not query or not self._maybe_load():
            return []
        embs = _embed_texts([query[:300]], timeout=1.5)
        if not embs:
            return []
        qv = _norm(embs[0])
        scored = []
        for topic, vec in zip(self._topics, self._vecs):
            sim = _dot(qv, vec)
            if sim >= min_sim:
                scored.append((sim, topic))
        scored.sort(reverse=True)
        return [(t, round(s, 4)) for s, t in scored[:top_k]]

    def _write_cache(self, topics: list[str], vecs: list[list[float]]) -> None:
        tmp = self.cache_path + ".tmp"
        parent = os.path.dirname(self.cache_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        h = hashlib.sha256("\n".join(topics).encode("utf-8")).hexdigest()[:16]
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"model": OLLAMA_EMBED_MODEL, "hash": h, "topics": topics, "vecs": vecs}, fh)
        os.replace(tmp, self.cache_path)
        self._loaded_mtime = -1.0

    def rebuild_from_rows(self, rows: list[tuple[str, str]], batch_size: int = 32) -> dict[str, Any]:
        """离线/后台构建 facts 向量缓存（每条取 topic + 前 320 字）。"""
        if not rows:
            return {"ok": False, "reason": "no facts"}
        with _WRITE_LOCK:
            topics: list[str] = []
            vecs: list[list[float]] = []
            for i in range(0, len(rows), batch_size):
                batch = rows[i : i + batch_size]
                inputs = [f"{t}：{str(c or '')[:320]}" for t, c in batch]
                embs = _embed_texts(inputs, timeout=30.0)
                if not embs:
                    return {"ok": False, "reason": "ollama embed failed", "done": len(topics)}
                for (t, _), v in zip(batch, embs):
                    topics.append(t)
                    vecs.append(_norm(v))
            self._write_cache(topics, vecs)
            self._maybe_load()
            return {"ok": True, "count": len(topics), "path": self.cache_path}

    def update_row(self, topic: str, content: str) -> dict[str, Any]:
        """单条 facts 写入后增量刷新向量缓存（供 remember 后台调用）。

        - 缓存文件不存在时返回 ok=False，不创建只含一条的残缺缓存（保持 FTS 降级）
        - 与全量重建共用写锁 + 原子替换（.tmp → os.replace）
        """
        topic = str(topic or "").strip()
        if not topic:
            return {"ok": False, "reason": "no topic"}
        with _WRITE_LOCK:
            if not self._maybe_load():
                return {"ok": False, "reason": "no cache"}
            embs = _embed_texts([f"{topic}：{str(content or '')[:320]}"], timeout=15.0)
            if not embs:
                return {"ok": False, "reason": "ollama embed failed"}
            vec = _norm(embs[0])
            try:
                i = self._topics.index(topic)
            except ValueError:
                self._topics.append(topic)
                self._vecs.append(vec)
            else:
                self._vecs[i] = vec
            self._write_cache(self._topics, self._vecs)
            self._maybe_load()
            return {"ok": True, "count": len(self._topics), "topic": topic}
