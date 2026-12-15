# -*- coding: utf-8 -*-
"""投票榜「这一期在投哪个池」的判断（2026-12-04 群友反馈）。

现象：
  ① 限三投票当天开始了，群里问「投票」还是出**限二**；
  ② 问「限三投票」数据是对的，但工具嘴上说「是 27 号的旧数据，投票还没开始」。

实测（2026-12-04 22:24，sub_key=20261127 一期）：
  key=191 限2：20 条，579/578/578/578/578 → 前 5 名极差 0.17%（齐平 = 目标集中、抢得凶）
  key=192 限3：30 条，567/518/503/…       → 前 5 名极差 14%，**正在投**

所以「光看有没有数据」分不出谁在投：服务端把上一个池的**最终结果**留在同一期号下。
判据改成两条：票数快照有没有变（硬）+ 前 5 名极差（启发式）。
"""
import pytest

import seer_vote as V

SETTLED = [{"id": i, "score": 579 if i else 579} for i in range(5)]
SETTLED = [{"id": 1, "score": 579}, {"id": 2, "score": 578}, {"id": 3, "score": 578},
           {"id": 4, "score": 578}, {"id": 5, "score": 578}]
LIVE = [{"id": 1, "score": 567}, {"id": 2, "score": 518}, {"id": 3, "score": 503},
        {"id": 4, "score": 460}, {"id": 5, "score": 430}]


def test_spread_ratio_separates_settled_from_live():
    """两个池的票数形状：一个前 5 名几乎同票，一个明显拉开。

    ⚠ 齐平**不代表**已结束 —— 是玩家集中投同一批目标抢出来的（2026-12-10 鱼片纠正）。
    """
    assert V._spread_ratio(SETTLED) < V.SETTLED_SPREAD
    assert V._spread_ratio(LIVE) >= V.SETTLED_SPREAD


def test_spread_ratio_handles_short_and_empty():
    """少于 5 条 / 全 0 票不能炸，也不能被误判成「在投」。"""
    assert V._spread_ratio([]) == 0.0
    assert V._spread_ratio([{"score": 10}, {"score": 3}]) == 0.0
    assert V._spread_ratio([{"score": 0}] * 6) == 0.0


def _fake_probe(pools):
    def _probe(key, **kw):
        return pools.get(key, {"sub_key": 0, "rows": [], "error": None})
    return _probe


def test_analyse_picks_live_pool_by_spread(monkeypatch):
    """窗口算不出来时（sub_key 不是周五那种），才轮到票数形状兜底。"""
    monkeypatch.setattr(V, "_vote_snap_path", lambda: None)      # 不落盘
    monkeypatch.setattr(V, "vote_window", lambda *a, **kw: None)  # 故意让窗口判据失效
    monkeypatch.setattr(V, "probe_latest_sync", _fake_probe({
        191: {"sub_key": 20261127, "rows": SETTLED, "error": None},
        192: {"sub_key": 20261127, "rows": LIVE, "error": None},
    }))
    a = V.analyse_pools_sync(account="x", password="y")
    assert a["active"] == 192
    assert a["basis"] == "spread"
    assert a["period"] == 20261127


def test_analyse_single_pool_wins(monkeypatch):
    """只有一个池有数据 → 直接选它，不用猜。"""
    monkeypatch.setattr(V, "_vote_snap_path", lambda: None)
    monkeypatch.setattr(V, "probe_latest_sync", _fake_probe({
        191: {"sub_key": 20261127, "rows": [], "error": None},
        192: {"sub_key": 20261127, "rows": LIVE, "error": None},
    }))
    a = V.analyse_pools_sync(account="x", password="y")
    assert a["active"] == 192 and a["basis"] == "only"


def test_analyse_no_data(monkeypatch):
    """两个池都没数据 → active=0，交给上层说「没有数据」。"""
    monkeypatch.setattr(V, "_vote_snap_path", lambda: None)
    monkeypatch.setattr(V, "probe_latest_sync", _fake_probe({}))
    a = V.analyse_pools_sync(account="x", password="y")
    assert a["active"] == 0 and a["basis"] == "none"


def test_analyse_detects_moving_pool_via_snapshot(monkeypatch):
    """快照对比优先于分散度：票数变了的那池就是在投的。"""
    monkeypatch.setattr(V, "_vote_snap_path", lambda: None)
    # 两个池的票数都很集中（极差都小），但 191 的票数相对上次变了
    monkeypatch.setattr(V, "_load_snap", lambda: {
        "191": {"period": 20261127, "scores": {"1": 500, "2": 578, "3": 578, "4": 578, "5": 578}},
        "192": {"period": 20261127, "scores": {"1": 579, "2": 578, "3": 578, "4": 578, "5": 578}},
    })
    monkeypatch.setattr(V, "_save_snap", lambda snap: None)
    monkeypatch.setattr(V, "probe_latest_sync", _fake_probe({
        191: {"sub_key": 20261127, "rows": SETTLED, "error": None},
        192: {"sub_key": 20261127, "rows": SETTLED, "error": None},
    }))
    a = V.analyse_pools_sync(account="x", password="y")
    assert a["active"] == 191 and a["basis"] == "snap"


def test_format_vote_never_claims_not_started():
    """旧文案「投票还没开始」是假消息（数据就是当期在投的），不许再出现。"""
    data = {"label": "准限制池（限3）", "sub_key": 20261127, "current_period": 20261204,
            "rows": [{"id": 1, "name": "甲", "score": 10}], "current_open": False}
    text = V.format_vote(data)
    assert "投票还没开始" not in text
    assert "2026-11-27" in text


def test_reply_never_explains_missing_period():
    """回执 / 图上都不许再解释「为什么期次不是日历上那一期」（2026-12-05 bot 复验建议）。

    期次标题里已经写了哪一期（「… 投票榜（2026-11-27 期，30 项）」），
    再补一句「最新一期是 X；Y 那一期没数据」等于同一件事说两遍，
    后半句还是拿不到的推断（晚建 / 接口异常分不清）→ 直接留白。
    """
    import pathlib
    src = (pathlib.Path(__file__).resolve().parent.parent / "main.py").read_text(encoding="utf-8")
    # 只盯会漏到群里的那半句；docstring 里「别再说『当期投票还没开始』」是告诫，要留着。
    assert "还没返回数据" not in src, "回执里又写回了拿不到的推断（期次说两遍）"


# ── 时间窗口（2026-12-10 鱼片指出的正解：过没过，直接比时间）─────────────

def _fake_window(*open_keys):
    """造一个假 vote_window：传进来的 key 是「窗口正开着」，其余 closed。"""
    import datetime as _dt

    def _w(key, sub_key, **kw):
        st = "open" if int(key) in open_keys else "closed"
        return {"state": st, "left": None,
                "start": _dt.datetime(2026, 12, 4, 12),
                "end": _dt.datetime(2026, 12, 10, 0)}
    return _w


def test_window_open_wins_over_spread(monkeypatch):
    """窗口正开着 → 直接按时间判，优先级高于票数形状。"""
    monkeypatch.setattr(V, "_vote_snap_path", lambda: None)
    monkeypatch.setattr(V, "vote_window", _fake_window(192))
    monkeypatch.setattr(V, "probe_latest_sync", _fake_probe({
        191: {"sub_key": 20261127, "rows": SETTLED, "error": None},
        192: {"sub_key": 20261127, "rows": LIVE, "error": None},
    }))
    a = V.analyse_pools_sync(account="x", password="y")
    assert a["active"] == 192
    assert a["basis"] == "window"


def test_window_open_can_pick_the_flat_pool(monkeypatch):
    """★ 关键：窗口说 191 在投，就算它的票数齐平也选它 ——
    齐平是玩家抢出来的，不代表没在投（2026-12-10 纠正）。"""
    monkeypatch.setattr(V, "_vote_snap_path", lambda: None)
    monkeypatch.setattr(V, "vote_window", _fake_window(191))
    monkeypatch.setattr(V, "probe_latest_sync", _fake_probe({
        191: {"sub_key": 20261127, "rows": SETTLED, "error": None},
        192: {"sub_key": 20261127, "rows": LIVE, "error": None},
    }))
    a = V.analyse_pools_sync(account="x", password="y")
    assert a["active"] == 191, "窗口开着就该选它，别被票数形状带偏"
    assert a["basis"] == "window"


def test_all_windows_passed_reports_closed(monkeypatch):
    """两个窗口都过了、票数也没动 → 直说不在投票时间，不硬挑一个说「在投」。"""
    monkeypatch.setattr(V, "_vote_snap_path", lambda: None)
    monkeypatch.setattr(V, "vote_window", _fake_window())     # 全 closed
    monkeypatch.setattr(V, "probe_latest_sync", _fake_probe({
        191: {"sub_key": 20261127, "rows": SETTLED, "error": None},
        192: {"sub_key": 20261127, "rows": LIVE, "error": None},
    }))
    a = V.analyse_pools_sync(account="x", password="y")
    assert a["basis"] == "closed"
    assert "不在投票时间" in a["why"]
    assert a["active"] in (191, 192)          # 仍然给一期数据，只是标明它不在投
