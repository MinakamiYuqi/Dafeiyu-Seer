# -*- coding: utf-8 -*-
"""P1 架构协同回归测试：
1. 进程级共享 Chromium 宿主（引用计数防误杀 + 闲置自动回收）
2. seer_config_card 与 seer_info/pet_configs 群友投稿目录的确定性协同
3. seer_info AliasHandler 只读合并 kb.sqlite.pet_alias
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest


class _FakeBrowser:
    def __init__(self) -> None:
        self.closed = False

    def is_connected(self) -> bool:
        return not self.closed

    async def close(self) -> None:
        self.closed = True


class _FakeChromium:
    def __init__(self, created: list[_FakeBrowser]) -> None:
        self._created = created

    async def launch(self, **kwargs):
        b = _FakeBrowser()
        self._created.append(b)
        return b


class _FakePlaywright:
    def __init__(self, created: list[_FakeBrowser]) -> None:
        self.chromium = _FakeChromium(created)
        self.stopped = False

    async def stop(self) -> None:
        self.stopped = True


def test_shared_chromium_host_refcount_and_idle_reclaim(monkeypatch):
    import render_core

    created: list[_FakeBrowser] = []
    started: list[_FakePlaywright] = []

    class _Starter:
        async def start(self):
            pw = _FakePlaywright(created)
            started.append(pw)
            return pw

    import playwright.async_api as pw_api

    monkeypatch.setattr(pw_api, "async_playwright", lambda: _Starter())

    host = render_core._SharedChromiumHost(idle_timeout_sec=0.06)

    async def _run():
        # 两个插件共享同一个 Chromium 实例，只启动 1 次
        b1 = await host.acquire("seer_expert")
        b2 = await host.acquire("seer_info")
        assert b1 is b2
        assert len(created) == 1
        assert set(host.stats()["owners"]) == {"seer_expert", "seer_info"}

        # 卸载 seer_info 时，seer_expert 仍在，不关闭共享浏览器
        closed1 = await host.release("seer_info")
        assert closed1 is False
        assert b1.is_connected() is True

        # 触发闲置自动回收
        host.touch("seer_expert")
        await asyncio.sleep(0.12)
        assert b1.is_connected() is False
        assert host.stats()["idle_closes"] >= 1

        # 回收后再次请求自动冷启新实例
        b3 = await host.acquire("seer_expert")
        assert b3 is not b1
        assert len(created) == 2

        # 最后一个 owner 释放后关闭浏览器
        closed2 = await host.release("seer_expert")
        assert closed2 is True
        assert b3.is_connected() is False
        assert started[-1].stopped is True

    asyncio.run(_run())


def test_shared_host_singleton_visible_via_sys_modules():
    import render_core

    sys.modules.pop(render_core._SHARED_HOST_MODULE, None)
    h1 = render_core.get_shared_browser_host()
    h2 = render_core.get_shared_browser_host()
    assert h1 is h2
    assert render_core._SHARED_HOST_MODULE in sys.modules


def test_find_player_config_uploads_and_generic_hint(tmp_path):
    from services.config_service import find_player_config_uploads, format_config_card_reply

    root = tmp_path / "pet_configs"
    d = root / "3432"
    d.mkdir(parents=True)
    (d / "1.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")
    (d / "1.json").write_text(
        json.dumps({"author": "鱼片", "note": "爆体配装"}, ensure_ascii=False),
        encoding="utf-8",
    )
    (d / "2.jpg").write_bytes(b"fakejpg")

    uploads = find_player_config_uploads(3432, configs_root=root)
    assert len(uploads) == 2
    assert uploads[0]["index"] == 1
    assert uploads[0]["author"] == "鱼片"

    # 旧单图布局兼容
    (root / "4766.webp").write_bytes(b"RIFFfake")
    legacy = find_player_config_uploads(4766, configs_root=root)
    assert len(legacy) == 1 and legacy[0]["index"] == 1

    # 泛化调用时附带群友投稿协同提示；显式定制调用时不附带噪音
    fake_prep = {
        "view": {
            "pet": {"id": 3432, "name": "圣灵谱尼"},
            "base": {"nature": "保守"},
            "battle": [{"cn": "体力", "value": 1000}],
            "mintmarks": [{"name": "九天"}],
            "notes": [],
            "warn": [],
        },
        "own": {},
        "inferred": [],
        "ev": "hp=252,sp_atk=252",
        "team_skip": "",
        "player_uploads": uploads,
        "is_generic_call": True,
    }
    txt_generic = format_config_card_reply(fake_prep, sent=True)
    assert "已有 2 套群友实拍配置投稿" in txt_generic
    assert "鱼片" in txt_generic

    fake_prep["is_generic_call"] = False
    txt_custom = format_config_card_reply(fake_prep, sent=True)
    assert "群友实拍配置投稿" not in txt_custom
