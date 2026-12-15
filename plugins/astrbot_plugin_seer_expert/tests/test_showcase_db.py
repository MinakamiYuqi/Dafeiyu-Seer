# -*- coding: utf-8 -*-
"""展示位「ID → 名字」必须和阵容同源（2026-11-28 bot 第二轮反馈）。

bot 在真机上看到的是这样的东西：

```
精灵 #4000（4000） / 性格 性格#12 / 刻印 未知刻印#42697 Lv5（宝石#1800126）
```

本地探针全都能翻译成中文 —— 差别只有一个：**找 seerapi.sqlite 的算法**。

  · `seer_pvp._seerapi_path()` 走 `_find_astrbot_instance()`（env → 向上找
    `core/data/plugin_data`），运行时布局能自愈
  · `seer_showcase` 原来自己拼 `Path(__file__).parent.parent / "plugin_data/..."`
    —— 插件在 `<实例>/core/data/plugins/<插件>/` 时往上一级是 `plugins/`，
    那儿根本没有 plugin_data → 返回 None → 四类 id→名字的查询**全部静默降级成 ID**
    （外层看起来「查到了 4 只」，所以谁都没报错）

规矩：路径算法只留一份，`seer_showcase._seerapi_path()` 必须委托 `seer_pvp`（坑 72 教训）。
"""
import struct
from pathlib import Path

import pytest


def _src() -> str:
    return (Path(__file__).resolve().parents[1] / "seer_showcase.py").read_text(encoding="utf-8")


def test_showcase_does_not_build_its_own_db_path():
    src = _src()
    assert "here.parent" not in src, "展示位不许自己拼库路径，必须复用 seer_pvp._seerapi_path()"
    assert "_pvp_seerapi_path" in src


def test_showcase_seerapi_path_matches_roster(data_dir, monkeypatch):
    """同一个实例下，两条路径解析结果必须一致（否则又是一份会漂的实现）。"""
    import seer_pvp
    import seer_showcase

    inst = Path(data_dir).parents[2]              # plugin_data → core/data → core → <实例>
    monkeypatch.setenv("ASTRBOT_INSTANCE", str(inst))
    monkeypatch.setattr(seer_pvp, "_SEERAPI_CACHE", None)

    want = seer_pvp._seerapi_path()
    got = seer_showcase._seerapi_path()
    assert got == want
    assert Path(got).is_file()


def test_parse_showcase_refuses_silent_id_fallback(monkeypatch):
    """库找不到时必须抛错，不许安静地吐一堆 `#4000`（就是这次 bot 看到的东西）。"""
    import seer_showcase

    monkeypatch.setattr(seer_showcase, "_seerapi_path", lambda: None)
    raw = b"\x00" * 8 + struct.pack(">34I", *([0] * 34))
    with pytest.raises(RuntimeError):
        seer_showcase.parse_showcase(raw)


# ── 出图：两个入口都得发图 ───────────────────────────────────────────────
def _main_src() -> str:
    return (Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8")


def test_showcase_tool_actually_sends_image():
    """bot 只会调 LLM 工具；工具不出图 = 鱼片永远收不到图（2026-11-28 实况）。"""
    src = _main_src()
    idx = src.index("async def tool_seer_showcase")
    body = src[idx:src.index("@filter.command", idx)]
    assert "_showcase_image" in body, "seer_showcase 工具必须出图"
    assert "_send_image" in body, "渲染完必须真的发出去"


def test_showcase_command_and_tool_share_image_helper():
    src = _main_src()
    assert src.count("self._showcase_image(") == 2, "命令和工具只许共用 _showcase_image，别再各写一份"


def test_showcase_command_actually_sends_image():
    """命令侧对称守卫：`/展示位` 也必须出图（bot 测不到命令，只能靠这条钉住）。"""
    src = _main_src()
    idx = src.index("async def cmd_showcase")
    body = src[idx:src.index("@llm_tool", idx)]
    assert "_showcase_image" in body
    assert "_send_image" in body

