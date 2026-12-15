# -*- coding: utf-8 -*-
"""回归守护：facts 写入后自动增量刷新 bge-m3 语义缓存（不依赖 Ollama）。"""
from __future__ import annotations

import json
import threading
import time

import kb_core.semantic_recall as sr
from kb_core.semantic_recall import FactSemanticIndex
from kb_core.facts_kb import FactsKBMixin


class _DummyFactsKB(FactsKBMixin):
    def __init__(self, kb_path: str) -> None:
        self._kb_path = kb_path


def _write_cache(path, topics, vecs):
    path.write_text(
        json.dumps({"model": "bge-m3", "hash": "x", "topics": topics, "vecs": vecs}),
        encoding="utf-8",
    )


def test_update_row_updates_existing_and_appends_new(tmp_path, monkeypatch):
    cache = tmp_path / "facts_vec_cache.json"
    _write_cache(cache, ["甲", "乙"], [[1.0, 0.0], [1.0, 0.0]])
    calls = []

    def fake_embed(texts, timeout=15.0):
        calls.append(list(texts))
        return [[0.0, 2.0]] * len(texts)

    monkeypatch.setattr(sr, "_embed_texts", fake_embed)
    idx = FactSemanticIndex(str(cache))
    res = idx.update_row("乙", "新的内容")
    assert res["ok"] is True
    assert calls == [["乙：新的内容"]]
    data = json.loads(cache.read_text(encoding="utf-8"))
    assert data["topics"] == ["甲", "乙"]
    assert data["vecs"][1] == [0.0, 1.0]

    res2 = idx.update_row("丙", "追加内容")
    assert res2["ok"] is True
    data = json.loads(cache.read_text(encoding="utf-8"))
    assert data["topics"] == ["甲", "乙", "丙"]
    assert data["vecs"][2] == [0.0, 1.0]


def test_update_row_skips_when_cache_missing(tmp_path, monkeypatch):
    cache = tmp_path / "facts_vec_cache.json"

    def fail_embed(*args, **kwargs):
        raise AssertionError("缓存不存在时不该调 Ollama")

    monkeypatch.setattr(sr, "_embed_texts", fail_embed)
    idx = FactSemanticIndex(str(cache))
    assert idx.update_row("甲", "内容")["ok"] is False
    assert not cache.exists()


def test_schedule_semantic_update_missing_cache_is_noop(tmp_path):
    kb = _DummyFactsKB(str(tmp_path / "kb.sqlite"))
    kb._schedule_semantic_update("甲", "内容")
    assert not (tmp_path / "facts_vec_cache.json").exists()


def test_remember_triggers_background_cache_refresh(tmp_path, monkeypatch):
    cache = tmp_path / "facts_vec_cache.json"
    _write_cache(cache, ["甲"], [[1.0, 0.0]])

    def fake_embed(texts, timeout=15.0):
        return [[0.0, 4.0]] * len(texts)

    monkeypatch.setattr(sr, "_embed_texts", fake_embed)
    kb = _DummyFactsKB(str(tmp_path / "kb.sqlite"))
    kb._schedule_semantic_update("甲", "更新后的内容")

    deadline = time.time() + 5.0
    data = None
    while time.time() < deadline:
        try:
            data = json.loads(cache.read_text(encoding="utf-8"))
            if data["vecs"][0] == [0.0, 1.0]:
                break
        except (OSError, ValueError):
            pass
        time.sleep(0.05)
    assert data is not None
    assert data["vecs"][0] == [0.0, 1.0]
    for t in threading.enumerate():
        if t.name == "seer-facts-vec-update":
            t.join(timeout=2.0)
