# -*- coding: utf-8 -*-
"""近期战力曲线：把 daily 的日级分数算成可直接塞进模板的 SVG 几何。

为什么要独立一个模块
--------------------
`_re/xm/score_curve.py` 是 PIL 原型（出独立 PNG，方便调版）。插件这边的渲染管线是
「HTML 模板 + Playwright 截图」，画不出 PIL 那种图。两处需要**同一套几何算法**，
所以本体放这里，原型脚本只当调试器用：

    seer_arena_view.player_rows()  查数  →  build_curve()  算几何  →  模板画 SVG

★ **口径只有一份**：曲线用的就是 player_rows 查出来的那批行，不再单独查库。
  所以「表里的场次」和「图上的点」永远同源，不会两套统计打架。

段位归一化（跟 `arena_monitor.decode_score` 同口径）
---------------------------------------------------
榜单分不是纯数字：**score = 段位码 × 100000 + 星数**
（0 学徒 / 1 猛将 / 2 天骄 / 3 王者 / 4 圣皇）。

直接画 400520 这种原始值，赛季更新大家掉到天骄（200xxx）时曲线整体下移 20 万，
图上看不出"其实是同一个号在涨"。所以映射成连续刻度：

    g = 段位码 × 101 + 星数

乘 101 而不是 100：段位边界不重叠，而且正好对上游戏规则 ——
圣皇 0 输一场 → 王者 100（404 ↘ 403，相邻一格）；王者 0 再输**停在 303**，不掉天骄。

跨段位**不拉开几何间距**（1 格就是 1 刻度）：拉大会把"掉一段"画成断崖，夸大损失。
靠 403.5 这类虚线分界 + 段位标签区分就够了。
"""
from __future__ import annotations

try:                                  # 正常运行时是包的一部分
    from .arena_caliber import eff_rate
except ImportError:                   # tests/ 会把插件目录塞进 sys.path，当顶层模块导入
    from arena_caliber import eff_rate

#: 段位码 → 名字。跟 arena_monitor.decode_score 的口径一致，别改顺序。
RANK_NAME = {0: "学徒", 1: "猛将", 2: "天骄", 3: "王者", 4: "圣皇"}

# ---- SVG 画布（viewBox 单位，模板里 width:100% 等比缩到 928px 内容宽）----
#: 左右只留一点点：让折线跟下面的表格左右对齐（PIL 原型留 84px 是因为它自带
#: Y 轴和边距，插件里外层已经有 26px padding 了）。
#: 首尾点的标签会略微超出 viewBox，模板里 svg 设了 overflow:visible。
VB_W = 1000
PAD_L, PAD_R = 26, 26
TOP, BASE = 38, 258          # 折线区上/下沿
VB_H = 292                   # 含底部日期行
#: 折线区最小刻度跨度 —— 小波动不放大（3 星变化不会画成剧烈锯齿）、大波动不压平
MIN_SPAN = 20


def decode(score: int) -> tuple[int, int]:
    """原始分 → (段位码, 星数)。"""
    return int(score) // 100000, int(score) % 100000


def norm(score: int) -> int:
    """原始分 → 归一化刻度。norm = 段位码×101 + 星数。"""
    rk, star = decode(score)
    return rk * 101 + star


def build_curve(uid: int, rows: list[dict]) -> dict:
    """日级行 → 模板要的几何数据失。算不了就返回 ``{"ok": False}``。

    Args:
        uid: 米米号（只用来回填，不影响几何）。
        rows: `seer_arena_view.player_rows()` 的结果，**date 降序**、字段含
              `date / matches / wins / draws / score`。

    Returns:
        dict：
          ok            能否画（没有一天带分数就是 False，模板退回纯表格）
          points        逐点：x / y / star / delta / played / label / date
          xlabels       日期刻度（按点数抽稀）
          boundaries    段位分界虚线 y + 标签文本（窗口内只有单段位时为空）
          cur_rank      当前段位名
          cur_star      当前星数（段内）
          net           窗口净变化（归一化刻度差 = 星数差，跨段位也准）
          tot_games     窗口总场次
          tot_wins      窗口总胜场
          rate          胜率百分比（整数），没场次就是 None
          n             画了几个点
          skipped       有记录但没分数的天数（老数据）
    """
    # rows 是 date desc；曲线要时间正序。没有分数的老数据跳过（图上的点必须有分）
    pts = [r for r in rows if r.get("score") is not None]
    pts.sort(key=lambda r: r["date"])
    if not pts:
        return {"ok": False}

    stars = [norm(r["score"]) for r in pts]
    star_val = [decode(r["score"])[1] for r in pts]
    n = len(pts)

    lo, hi = min(stars), max(stars)
    span = max(hi - lo, MIN_SPAN)
    y_lo, y_hi = lo - 0.15 * span, hi + 0.15 * span
    pw = VB_W - PAD_L - PAD_R

    def px(i: int) -> float:
        if n == 1:
            return PAD_L + pw / 2
        return PAD_L + pw * i / (n - 1)

    def py(v: float) -> float:
        return BASE - (v - y_lo) / (y_hi - y_lo) * (BASE - TOP)

    # 标签防重叠三层（跟 PIL 原型一致，20 天以内其实只用到后两条）：
    #   ① >=25 点时间隔标（30 天档点距只有 28px，3 位数标签会互相压）
    #   ② 连着几天星数一样 → 只标第一个和最后一个
    dense = n >= 25
    points = []
    for i, r in enumerate(pts):
        same_prev = i > 0 and star_val[i] == star_val[i - 1]
        show = not (dense and i % 2 == 1 and i != n - 1)
        if show and same_prev and i != n - 1:
            show = False
        points.append({
            "date": r["date"][5:],
            "x": round(px(i), 1),
            "y": round(py(stars[i]), 1),
            "v": stars[i],                       # 归一化刻度（调试脚本画 PIL 版用）
            "star": star_val[i],
            "delta": (stars[i] - stars[i - 1]) if i else None,
            "played": (r.get("matches") or 0) > 0,
            "label": show,
        })

    # x 轴日期按点数抽稀（20 天给 6 个，7 天全给 —— 原图就是这个密度）
    step = max(1, (n + 9) // 10)
    xlabels = [{"x": round(px(i), 1), "t": pts[i]["date"][5:]}
               for i in range(n) if i % step == 0 or i == n - 1]
    # 最后一个点如果离前一个刻度太近就不重复标
    if len(xlabels) >= 2:
        last, prev = xlabels[-1], xlabels[-2]
        if abs(last["x"] - prev["x"]) < 42:
            xlabels.pop(-2)

    # 跨段位分界虚线：窗口里出现两个以上不同段位才画，画在较低段的上界
    rks = {decode(r["score"])[0] for r in pts}
    boundaries = []
    if len(rks) > 1:
        for rk in sorted(rks)[:-1]:
            boundary = rk * 101 + 100.5
            if y_lo <= boundary <= y_hi:
                boundaries.append({
                    "y": round(py(boundary), 1),
                    "v": boundary,
                    "text": f"{RANK_NAME.get(rk, '?')} ｜ {RANK_NAME.get(rk + 1, '?')}",
                })

    cur_rk, cur_star = decode(pts[-1]["score"])
    tot_games = sum(int(r.get("matches") or 0) for r in pts)
    tot_wins = sum(int(r.get("wins") or 0) for r in pts)
    tot_draws = sum(int(r.get("draws") or 0) for r in pts)

    # ★ 口径必须跟卡片下面的合计行一致：两边都走 `arena_caliber.eff_rate`
    #   （折多少分由 `DRAW_WEIGHT` 一个参数决定，别再各写一份公式）。
    #   曲线汇总如果只算纯胜场，同屏会出现「胜率 40%」和「得分率 48.6%」两个数
    #   —— 2026-12-09 抓到过这个矛盾，已统一。
    rate = eff_rate(tot_wins, tot_draws, tot_games)
    # 表格按 date 查星数/日变化/当天得分率；delta 是「跟前一个有分数的日子」的差 ——
    # 中间哪天缺分数，那天的变化就跨了两天，这是应有的口径（图上同理）。
    by_date = {
        pts[i]["date"]: {"star": star_val[i],
                         "delta": (stars[i] - stars[i - 1]) if i else None,
                         "rate": eff_rate(int(pts[i].get("wins") or 0),
                                          int(pts[i].get("draws") or 0),
                                          int(pts[i].get("matches") or 0))}
        for i in range(n)
    }
    return {
        "ok": True,
        "uid": uid,
        "points": points,
        "xlabels": xlabels,
        "boundaries": boundaries,
        "by_date": by_date,
        "vb_w": VB_W,
        "vb_h": VB_H,
        "base": BASE,
        "pad_l": PAD_L,
        "pad_r": PAD_R,
        # y 轴口径（PIL 调试脚本也拿这两个值算像素，省得公式写两遍）
        "y_lo": y_lo,
        "y_hi": y_hi,
        "cur_rank": RANK_NAME.get(cur_rk, "?"),
        "cur_star": cur_star,
        "net": stars[-1] - stars[0],
        "tot_games": tot_games,
        "tot_wins": tot_wins,
        "tot_draws": tot_draws,
        "rate": rate,
        "n": n,
        "skipped": len(rows) - n,
    }
