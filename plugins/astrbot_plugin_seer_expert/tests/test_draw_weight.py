# -*- coding: utf-8 -*-
"""平局权重的口径守卫：**只能有一处真源，而且真源必须是 0.25**。

## 为什么会有这条

2026-12-10 鱼片要把「平局算半胜」改成「算 1/4 胜」，一查才发现这个数散在：

```
seer_arena_view.py   8 处裸写 (w + 0.5 * d)
arena_curve.py       1 处（还自带一个局部 _rate）
main.py              1 处
_re/xm/arena_monitor.py        DRAW_WEIGHT = 0.5   ← 真源
_re/xm/paired_analysis.py      import 了又自己赋 0.5（回落副本）
_re/xm/score_sensitivity.py    同上，而且评级分档还是旧值 74/68
```

十处硬编码 + 三个常量，逐个替换必漏一个 —— 漏掉的那处会在图上和别的数字打架。

## 现在怎么保证

`arena_caliber.py` 是插件侧唯一真源（`DRAW_WEIGHT` + `eff_rate`），
`seer_arena_view` / `arena_curve` / `main` 全部从它取。监控侧另有一份
`arena_monitor.DRAW_WEIGHT`（两个进程不能互相 import），改的时候要一起改，
那条靠 `_re/xm` 那边的注释提醒，不在这里断言（插件测试不依赖工作区 _re 目录）。

下面最后一条用例是真正的防线：**源码里不许再出现裸的 0.5 折平公式**。
"""
import re
from pathlib import Path

import arena_curve
import arena_caliber
import seer_arena_view as V

PLUGIN = Path(__file__).resolve().parent.parent

#: 找 (w + 0.5 * d) / (0.5 * draws) 这类裸公式；注释里的历史说明不算（只扫代码行）
_RAW = re.compile(r"0\.5\s*\*\s*(d|draws|tot_d)\b")


def test_draw_weight_is_quarter() -> None:
    """口径值本身：平局折 1/4 胜（2026-12-10 鱼片定的）。"""
    assert arena_caliber.DRAW_WEIGHT == 0.25


def test_eff_rate_applies_weight() -> None:
    """得分率怎么算 —— 拿「全平」和「全胜」两个极端钉住公式。"""
    # 10 场全平：得分率应正好等于权重 ×100 = 25%
    assert arena_caliber.eff_rate(0, 10, 10) == 25.0
    # 10 场全胜：100%
    assert arena_caliber.eff_rate(10, 0, 10) == 100.0
    # 5 胜 0 平 10 场：50%
    assert arena_caliber.eff_rate(5, 0, 10) == 50.0
    # 0 场：None（默认值由调用方给）
    assert arena_caliber.eff_rate(0, 0, 0) is None


def test_single_source_of_truth() -> None:
    """别的模块拿到的必须是同一个函数对象，而不是自己又写一份。"""
    assert V.eff_rate is arena_caliber.eff_rate
    assert arena_curve.eff_rate is arena_caliber.eff_rate


def test_no_raw_half_literal_in_formula() -> None:
    """源码里不许再写裸 0.5 折平公式 —— 要改就改 arena_caliber.DRAW_WEIGHT。"""
    bad: list[str] = []
    for name in ("seer_arena_view.py", "arena_curve.py"):
        p = PLUGIN / name
        for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
            code = line.split("#", 1)[0]          # 注释里的历史说明放过
            if _RAW.search(code):
                bad.append(f"{name}:{i}: {line.strip()}")
    assert not bad, "又写了裸 0.5 折平公式，改用 arena_caliber.eff_rate：\n" + "\n".join(bad)


def test_build_curve_daily_rate_uses_weight() -> None:
    """曲线日表里「当天得分率」也必须走同一口径。

    ★ 这条是有来历的：2026-12-10 把 0.5 改 0.25 时删掉了 arena_curve 的局部
      `_rate()`，却漏改 `by_date` 里那一处调用 —— 212 个测试全绿，直到本地渲染
      战绩卡才炸 `NameError: name '_rate' is not defined`。
      根因是**没有任何测试跑过「多天 + 有平局」的 build_curve**，这个洞现在补上。
    """
    rows = [
        {"date": "2026-12-09", "score": 400000, "matches": 10, "wins": 8, "draws": 0},
        {"date": "2026-12-08", "score": 400000, "matches": 10, "wins": 4, "draws": 4},
    ]
    c = arena_curve.build_curve(123, rows)
    assert c["ok"] is True
    # 4 胜 4 平 10 场：(4 + 0.25×4) / 10 = 50.0%
    assert c["by_date"]["2026-12-08"]["rate"] == 50.0
    # 汇总 12 胜 4 平 20 场：(12 + 0.25×4) / 20 = 65.0%
    assert c["rate"] == 65.0
