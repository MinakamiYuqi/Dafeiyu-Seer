# -*- coding: utf-8 -*-
"""战绩口径常量 —— **插件侧唯一真源**。

只放「会被调、有出处、跨文件复用」的口径参数：

```
DRAW_WEIGHT   平局折几场胜
eff_rate()    得分率 =（胜 + 平 × 权重）/ 总场
```

为什么单独一个文件：`seer_arena_view` / `arena_curve` / `main` 三处都要这个数，
而 `seer_arena_view` 又依赖 `arena_curve`（曲线几何）—— 常量塞进任何一个都会循环 import。

★ **不放进来的**：曲线刻度（段位码 × 101）、跨段位虚线位置、字号、颜色、间距 ——
  那些是布局几何，改一个不会影响别处；抽成常量只会让人多跳一层、还得记住名字。

★ 监控侧另有一份同名常量（`_re/xm/arena_monitor.py` 的 `DRAW_WEIGHT`）：
  两个进程不能互相 import（插件不能依赖 _re；监控也不该去拉 astrbot），
  所以是「两份实现、一个口径」—— **改这个值必须同时改那边**，否则
  战绩卡（插件自己算）和精灵榜（board 里带过来的分析得分 / 评级）会打架。
"""
from __future__ import annotations

#: 平局折算权重。
#:
#: 2026-12-10 鱼片把 0.5 调成 0.25。依据是真库统计（297585 人次场）：
#: 平局占 17.8%，但精灵之间从 4.1% 到 30.4% —— 按半胜折算会把「平局多」的精灵
#: 整体抬高（全服平均得分率 61.5% → 折成 1/4 后 57.1%）。
#: 口径含义：平局比输强，但远不如赢。
DRAW_WEIGHT = 0.25


def eff_rate(wins: float, draws: float, matches: float,
             ndigits: int = 1) -> float | None:
    """得分率（%）=（胜 + 平 × `DRAW_WEIGHT`）/ 总场 × 100。

    ★ 这**不是**纯胜率：胜率列带 `*` 的精灵就是含平局的，会出现「0 胜但 25%」。
      对外一律叫「得分率」，折多少分由 `DRAW_WEIGHT` 一个参数决定。
    总场为 0（或 None）时返回 None；默认值由调用方自己给（有的地方用 0.0）。
    """
    if not matches:
        return None
    return round((wins + DRAW_WEIGHT * (draws or 0)) / matches * 100, ndigits)
