# -*- coding: utf-8 -*-
"""阵容文字回执（bot 反馈第 3/4 条）+ 展示位账号通道的静态守卫。

背景（bot 2026-11-28 11:00 反馈，第一轮就报「有点严重」）：
  ① `/展示位` 和 `seer_showcase` 两个入口**都进不去**，报
     `RuntimeError: 缺服务账号：设 SEER_ACCOUNT / SEER_PASSWORD`。
     根因：两条入口直连 `query_showcase_sync(target)`，而模块里的
     `_creds(None, None)` **只读环境变量**，绕开了插件配置里的
     `seer_account` / `seer_password` —— 和 `seer_roster` / `seer_pvp`
     两条老通道不一致。修法：所有入口统一走 `Main._query_showcase()`
     （配置账号优先 + 共用 `_seer_io_lock`，服务号同一时刻只能一个在线）。
  ② `seer_roster` 的文字回执只说「共 12 只」，名字和「装了几颗刻印」全在图里，
     纯文字场景没法复述阵容。
"""
import re
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]


def _pet(pid, name=None, marks=(0, 0, 0)):
    p = {"id": pid, "mintmarks": list(marks)}
    if name:
        p["name"] = name
    return p


# ── 刻印格数：只能数个数，不许猜名字（41635 只给实例 ID）───────────────
def test_mintmark_count_counts_nonzero_slots():
    import seer_pvp

    assert seer_pvp.mintmark_count({"mintmarks": [0, 0, 0]}) == 0
    assert seer_pvp.mintmark_count({"mintmarks": [123, 0, 456]}) == 2
    assert seer_pvp.mintmark_count({"mintmarks": [1, 2, 3]}) == 3
    assert seer_pvp.mintmark_count({}) == 0


# ── 文字回执：名字清单 + 每只刻印 N/3 ───────────────────────────────────
def test_format_roster_lists_names_and_mark_counts():
    import seer_pvp

    data = {
        "target": 123456789,
        "queriedAt": 1_700_000_000,
        "error": None,
        "profile": {},
        "roster": {
            "count": 3,
            "pets": [],
            "attack": [_pet(4000, "薇尔诗", (11, 12, 13)),
                       _pet(3383, "无限自由", (21, 0, 0))],
            "standby": [_pet(3467, "不灭·艾恩斯")],
        },
    }
    text = seer_pvp.format_roster(data)
    assert "共 3 只（出战 2 / 待命 1）" in text
    assert "出战：薇尔诗 刻印3/3、无限自由 刻印1/3" in text
    assert "待命：不灭·艾恩斯 刻印0/3" in text
    assert "未知" not in text and "未获取" not in text


def test_format_roster_falls_back_to_pid_without_name():
    import seer_pvp

    data = {"target": 1, "queriedAt": 1_700_000_000, "error": None, "profile": {},
            "roster": {"count": 1, "attack": [_pet(4661)], "standby": []}}
    assert "#4661 刻印0/3" in seer_pvp.format_roster(data)


def test_format_roster_error_branch_has_no_name_list():
    import seer_pvp

    text = seer_pvp.format_roster({"target": 42, "error": "TimeoutError: 等 41635 超时"})
    assert text.startswith("查询 42 阵容失败")
    assert "出战：" not in text


# ── 展示位账号通道：静态守卫（防「入口自己拼账号」再来一次）─────────────
def _main_src() -> str:
    return (PLUGIN / "main.py").read_text(encoding="utf-8")


def test_showcase_entry_passes_accounts():
    src = _main_src()
    assert "asyncio.to_thread(query_showcase_sync, int(target), acc, pwd)" in src
    # 不许再出现「只传目标号、不传账号」的调用 —— 就是这次 bot 报的那个 bug
    bad = re.search(r"query_showcase_sync\s*,\s*int\([A-Za-z_]+\)\s*\)", src)
    assert bad is None, f"有入口绕过 _query_showcase 直连底层（缺账号）：{bad.group(0)}"


def test_showcase_entries_share_one_entry():
    src = _main_src()
    # 命令 + LLM 工具，两条入口都必须走同一个 _query_showcase
    assert src.count("self._query_showcase(") == 2


def test_showcase_entry_uses_lock_and_config_creds():
    src = _main_src()
    idx = src.index("async def _query_showcase")
    body = src[idx:idx + 2000]
    assert "self._seer_creds()" in body, "账号必须走配置优先的 _seer_creds()"
    assert "async with self._seer_io_lock" in body, "服务号同一时刻只能一个在线，必须串行"
