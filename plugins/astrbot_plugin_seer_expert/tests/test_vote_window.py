# -*- coding: utf-8 -*-
"""投票期窗口推算：接口里没有时间字段，只能按官方节奏算。

锚点来自鱼片 2026-12-10 提供的游戏内界面原文（两条都逐字对得上）：

    限制级   11月27日12点 ~ 12月3日0点
    准限制级 12月4日12点 ~ 12月10日0点

即：**周五 12:00 开，到下周四 00:00 关**。两池共用同一个 sub_key（12-04 那期
界面发的仍然是 20261127），所以 sub_key 是「这一轮的起点」，限2 占自己那周、
限3 顺延一周。
"""
from __future__ import annotations

import datetime as dt

from seer_vote import fmt_window, vote_window

#: 那一轮的起点（周五）
SUB = 20261127


def _at(y, m, d, hh=0, mm=0) -> dt.datetime:
    return dt.datetime(y, m, d, hh, mm)


def test_limit2_window_matches_official() -> None:
    """限2：11-27 12:00 ~ 12-03 00:00。"""
    w = vote_window(191, SUB, now=_at(2026, 12, 1, 9, 30))
    assert w is not None
    assert w["start"] == _at(2026, 11, 27, 12)
    assert w["end"] == _at(2026, 12, 3, 0)


def test_quasi_window_matches_official() -> None:
    """限3：12-04 12:00 ~ 12-10 00:00（顺延一周）。"""
    w = vote_window(192, SUB, now=_at(2026, 12, 9, 22))
    assert w is not None
    assert w["start"] == _at(2026, 12, 4, 12)
    assert w["end"] == _at(2026, 12, 10, 0)


def test_three_states() -> None:
    """未开始 / 进行中 / 已结束。"""
    assert vote_window(192, SUB, now=_at(2026, 12, 4, 11))["state"] == "upcoming"
    assert vote_window(192, SUB, now=_at(2026, 12, 4, 12))["state"] == "open"
    assert vote_window(192, SUB, now=_at(2026, 12, 10, 0))["state"] == "open"   # 边界含
    assert vote_window(192, SUB, now=_at(2026, 12, 10, 0, 1))["state"] == "closed"


def test_left_only_when_open() -> None:
    w = vote_window(192, SUB, now=_at(2026, 12, 9, 22))
    assert w["left"] == dt.timedelta(hours=2)
    assert vote_window(192, SUB, now=_at(2026, 12, 11))["left"] is None


def test_bad_sub_key_returns_none() -> None:
    """形状不对就**不硬算** —— 宁可图上不显示时间，也别印一个错的。"""
    assert vote_window(191, 0) is None
    assert vote_window(191, 2026122) is None          # 7 位
    assert vote_window(191, 2026122 - 0) is None
    assert vote_window(191, 20261126) is None         # 周四，不是那一轮的起点
    assert vote_window(191, 20261399) is None         # 不存在的日期


def test_fmt_window_wording() -> None:
    """文案：进行中带倒计时；**「已结束」不写**（服务端晚建期次，断言「结束」会变假消息）。"""
    s = fmt_window(vote_window(192, SUB, now=_at(2026, 12, 9, 22)))
    assert "12-04 12:00 ~ 12-10 00:00" in s
    assert "还剩 2 小时" in s
    assert "还剩 2 小时 0 分" not in s                  # 分钟为 0 时不拖尾巴
    # 过了截止日：只报区间，不写「已结束」
    closed = fmt_window(vote_window(191, SUB, now=_at(2026, 12, 20)))
    assert closed == "11-27 12:00 ~ 12-03 00:00"
    assert "已结束" not in closed
    assert fmt_window(vote_window(192, SUB, now=_at(2026, 12, 1))).endswith("（还没开始）")
    assert fmt_window(None) == ""
