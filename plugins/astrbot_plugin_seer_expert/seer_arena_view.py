# -*- coding: utf-8 -*-
"""巅峰数据看板：**只搬运本地整理好的数据，不做统计计算**。

监控进程（`_re/xm/arena_monitor.py`）负责采集与聚合，物化两份东西到 plugin_data：

```
arena_board.json   榜单看板：覆盖率 / 套装汇总 / 套装实战分布 / 精灵×套装榜
arena.db           原始库：只用来查「某个米米号近 N 天的日战绩」
```

本模块的职责只有三件：
  ① 读 json / 查那张日表
  ② 把结果塞进模板
  ③ Playwright 截图成 PNG

**口径提醒（对外必须说清）**：数字是「携带口径」——一场赢，当时携带的精灵各记 1 场 1 胜，
所以各精灵的场次**不能相加**；平局按 1/4 胜计（权重见 `arena_caliber.DRAW_WEIGHT`）。
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

try:                                  # 正常运行时是包的一部分
    from .arena_curve import build_curve
except ImportError:                   # tests/ 会把插件目录塞进 sys.path，当顶层模块导入
    from arena_curve import build_curve

_TPL_DIR = os.path.join(os.path.dirname(__file__), "templates", "arena_card")
_TPL_FILE = "template.html.j2"

try:                                  # 正常运行时是包的一部分
    from .arena_caliber import eff_rate
except ImportError:                   # tests/ 会把插件目录塞进 sys.path，当顶层模块导入
    from arena_caliber import eff_rate


def board_path(data_dir: str) -> Path:
    return Path(data_dir) / "arena_board.json"


def db_path(data_dir: str) -> Path:
    return Path(data_dir) / "arena.db"


def load_board(data_dir: str) -> dict | None:
    """读榜单看板。文件不存在（监控没跑过）时返回 None，让调用方给提示。"""
    p = board_path(data_dir)
    if not p.is_file():
        return None
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    d["_age_min"] = round((os.path.getmtime(p) and
                           (__import__("time").time() - os.path.getmtime(p)) / 60) or 0, 1)
    return d


def load_heartbeat(data_dir: str) -> dict | None:
    """读监控心跳（`arena_heartbeat.json`）。没有就返回 None。

    ★ 2026-11-21 加：心跳停了 = 监控挂了。以前只能靠人翻日志时间才发现。
    返回里带 `age_min`（距今多少分钟），调用方自己决定多少分钟算"挂了"。
    """
    p = Path(data_dir) / "arena_heartbeat.json"
    if not p.is_file():
        return None
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    try:
        d["age_min"] = round((__import__("time").time() - float(d.get("ts") or 0)) / 60, 1)
    except (TypeError, ValueError):
        d["age_min"] = None
    return d


def _parse_hm(s: str) -> tuple[int, int]:
    """'11:00' → (11, 0)。"""
    h, m = str(s).split(":")
    return int(h), int(m)


def _day_windows(day, raw) -> list[tuple[datetime, datetime]]:
    """把作息表里的一组 "HH:MM" 区间套到指定日期上。"""
    out = []
    for a, b in raw or []:
        ah, am = _parse_hm(a)
        bh, bm = _parse_hm(b)
        out.append((datetime(day.year, day.month, day.day, ah, am),
                    datetime(day.year, day.month, day.day, bh, bm)))
    return out


def monitor_state(hb: dict | None, now: datetime | None = None) -> dict:
    """判断「监控现在该不该是新鲜的」，并算出下一次开盘时间。

    ★ 2026-11-23 十四号鱼加。原来 bot 只看「心跳 > 15 分钟」就报「监控可能挂了」，
      不知道竞技几点关门 —— 23:30 收盘后、每天 10:55 起采前，任何一次问榜都会
      白报一次警（2026-11-22 23:08 被群友当场指出「竞技 23:30 就关门了，白报了」）。
      作息表由监控写进心跳（`schedule` 字段），这里只读不抄 —— 窗口表只有一份真相。

    Args:
        hb: `load_heartbeat()` 的返回。心跳里带 `schedule` 才判得了。
        now: 当前时间（测试用）；None 取系统时间。

    Returns:
        dict：
          should_be_fresh  True  = 现在本该每 3 分钟刷一次 → 心跳停了就是真故障
                           False = 竞技关门/未开盘，心跳不动是正常作息
                           None  = 心跳里没有作息表（旧版监控写的），别下结论
          age_min          心跳距今多少分钟
          in_window        是否落在「该有新鲜数据」的时段（含开盘前基线、封账 3 分钟）
          window_end       当前窗口收盘时刻 'HH:MM'
          next_open        下一次开始采集的时刻 'MM-DD HH:MM'
          next_open_hm     同上，只取 'HH:MM'
    """
    now = now or datetime.now()
    age = (hb or {}).get("age_min")
    # 数据时刻优先用 last_collect（监控重启时它还是上次采集时刻）；
    # 老心跳没有这个字段才退回 iso。
    last_iso = (hb or {}).get("last_collect") or (hb or {}).get("iso") or ""
    data_age = age
    if last_iso:
        try:
            _d = (now - datetime.strptime(last_iso, "%Y-%m-%d %H:%M:%S")).total_seconds() / 60
            # 解析结果比 0 还早说明有心跳/时钟不一致，信监控自己报的 age_min
            data_age = round(_d if _d >= 0 else (age or 0), 1)
        except ValueError:
            data_age = age
    sched = (hb or {}).get("schedule") or None
    if not sched:
        return {"should_be_fresh": None, "age_min": age, "data_age_min": data_age,
                "last_collect": last_iso, "in_window": None,
                "window_end": "", "next_open": "", "next_open_hm": ""}
    lead = int(sched.get("lead_min") or 0)
    seal = int(sched.get("seal_min") or 0)
    in_win = False
    cur_end = None
    last_end = None
    nxt = None
    # 从昨天扫到后天：昨天为了「刚过零点时还能说出上一个窗口几点收的」，
    # 后天为了「周末最后一窗结束后，下一次开盘在后天（周一）」。
    for delta_days in (-1, 0, 1, 2):
        day = (now + timedelta(days=delta_days)).date()
        raw = sched.get("weekend") if day.weekday() >= 5 else sched.get("weekday")
        for start, end in _day_windows(day, raw):
            lead_at = start - timedelta(minutes=lead)
            close_at = end + timedelta(minutes=seal)
            if lead_at <= now < close_at:
                in_win = True
                cur_end = end
            elif now >= close_at:
                last_end = end
            elif now < lead_at and nxt is None:
                nxt = lead_at
    # 关门后 8 小时内还说得出「几点收的」；再往前就是「不在开放时段」了，
    # 免得早上 8 点回一句「已关门（昨天 23:30 收）」显得莫名其妙。
    if cur_end is None and last_end is not None and now - last_end <= timedelta(hours=8):
        cur_end = last_end
    return {
        "should_be_fresh": in_win,
        "age_min": age,
        "data_age_min": data_age,
        "last_collect": last_iso,
        "in_window": in_win,
        "window_end": cur_end.strftime("%H:%M") if cur_end else "",
        "next_open": nxt.strftime("%m-%d %H:%M") if nxt else "",
        "next_open_hm": nxt.strftime("%H:%M") if nxt else "",
    }


def prune_pngs(data_dir: str, pattern: str = "arena_player_*.png",
               keep_days: int = 7, keep_max: int = 200) -> int:
    """清理「发完就没用」的临时图，返回删掉的张数。

    ★ 2026-11-23（十四号鱼）：`_arena_send` 每发一次图就在 plugin_data 落一张，
      看板那三张是固定名（每次覆盖、不涨），**玩家战绩图是 `arena_player_<uid>.png`，
      一人一张、只增不减** —— 实测已经 8 张 2.8 MB，攒一年能到几千张、几百 MB，
      比数据库还大。而它们发完就没用了。

    两条规则，先保时间再保数量：
      · 超过 keep_days 天没被重画的，删
      · 剩下的如果还超过 keep_max 张，按 mtime 从旧到新删到 keep_max

    Args:
        data_dir: 本插件的 plugin_data 目录。
        pattern: 文件名通配。默认只清玩家图 —— 看板图是固定名，覆盖写，不用清。
        keep_days: 保留最近多少天。
        keep_max: 无论多新，最多留多少张（防一天之内刷几百个号也堆爆）。

    Returns:
        实际删除的文件数。删不掉（被占用等）就跳过，不抛异常。
    """
    p = Path(data_dir)
    if not p.is_dir():
        return 0
    files = [f for f in p.glob(pattern) if f.is_file()]
    if not files:
        return 0
    cutoff = datetime.now().timestamp() - keep_days * 86400
    removed = 0
    alive = []
    for f in files:
        try:
            if f.stat().st_mtime < cutoff:
                f.unlink()
                removed += 1
            else:
                alive.append(f)
        except OSError:
            continue
    if len(alive) > keep_max:
        alive.sort(key=lambda x: x.stat().st_mtime)
        for f in alive[:len(alive) - keep_max]:
            try:
                f.unlink()
                removed += 1
            except OSError:
                continue
    return removed


def prune_all_arena_pngs(data_dir: str, keep_days: int = 7, keep_max: int = 80) -> int:
    """清理全部会随查询无限增长的 arena 临时图（player / lineup / petusers）。"""
    total = 0
    for pat in ("arena_player_*.png", "arena_lineup_*.png", "arena_petusers_*.png"):
        total += prune_pngs(data_dir, pattern=pat, keep_days=keep_days, keep_max=keep_max)
    return total


def player_rows(data_dir: str, uid: int, days: int = 7) -> list[dict]:
    """某个米米号近 N 天的日战绩。只读 daily 表，不做任何推算。

    `score` 是当天 22:00 收盘的榜单原始分（段位码×100000 + 星数）；早期的
    老行这两列还没加上，会是 None —— 卡片照常显示，只是那天不上曲线
    （`arena_curve.build_curve` 会跳过，并在返回值里报 skipped）。
    """
    p = db_path(data_dir)
    if not p.is_file():
        return []
    con = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)
    try:
        rows = con.execute(
            "select date, fight_end - fight_start, win_end - win_start, score_end"
            " from daily where uid = ? order by date desc limit ?",
            (int(uid), int(days))).fetchall()
        draws = dict(con.execute(
            "select date(ts, 'unixepoch', 'localtime') d, count(*) from matches"
            " where uid = ? and kind = 'draw' group by d", (int(uid),)).fetchall())
    finally:
        con.close()
    out = []
    for date, f, w, se in rows:
        f = int(f or 0)
        w = int(w or 0)
        d = int(draws.get(date, 0))
        out.append({"date": date, "matches": f, "wins": w, "draws": d,
                    "score": int(se) if se is not None else None,
                    "rate": eff_rate(w, d, f)})
    return out


async def _render(ctx: dict, width: int = 980, timeout_ms: int = 25000) -> bytes:
    """模板 → HTML(autoescape) → 共享 Playwright 截图。"""
    try:
        from .render_core import render_template_to_bytes
    except ImportError:  # pragma: no cover
        from render_core import render_template_to_bytes
    return await render_template_to_bytes(
        _TPL_DIR,
        _TPL_FILE,
        ctx,
        viewport_width=width,
        viewport_height=800,
        scale=2.0,
        timeout_ms=timeout_ms,
        settle_ms=250,
    )


async def render_board(board: dict, kind: str = "pets", top: int = 20,
                       suit: str = "") -> bytes:
    """榜单看板出图。kind: pets（按套装分区的精灵榜）/ suits / dist。

    suit: 只出这一个套装（按名字包含匹配，例：「晨曦」）。空 = 全部套装连成长图。
    """
    pets: list[dict[str, Any]] = []
    groups: list[dict[str, Any]] = []
    if kind == "pets":
        names = board.get("pet_names") or {}

        def _nm(p: dict) -> dict:
            r = dict(p)
            r["name"] = names.get(str(p.get("monster_id")), f"ID {p.get('monster_id')}")
            r["rate"] = r.get("rate") or 0
            r["score"] = r.get("score") or 0
            r["pick"] = r.get("pick") or 0
            return r

        pets = [_nm(p) for p in (board.get("pets") or [])[:top]]
        # ★ 2026-11-21：按套装分区（照小苍星成品图）。各组条数在数据层已经截好，
        #   这里**不要再按 top 截** —— top=20 会把晨曦 94 只砍成 20 只。
        want = (suit or "").strip()
        for g in (board.get("pets_by_suit") or []):
            sname = g.get("suit") or "未识别"
            if want and want not in sname:
                continue
            groups.append({"suit": sname,
                           "count": len(g.get("rows") or []) or (g.get("count") or 0),
                           "matches": g.get("matches") or 0,
                           "rows": [_nm(p) for p in (g.get("rows") or [])]})
        if want and not groups:      # 指定的套装没数据 → 别出空白图
            groups = []
    return await _render({
        "mode": kind,
        "title": {"pets": "精灵 × 套装 战绩榜",
                  "suits": "套装战绩汇总",
                  "dist": "套装实战分布"}.get(kind, "巅峰看板"),
        "generated_at": board.get("generated_at", "-"),
        # ★ 2026-12-12：池子 epoch。榜单只算「本池」的数据，图上必须写清从哪天起，
        #   否则看的人会以为是全历史 —— 换池后旧池的限2 精灵在新池可能直接被禁。
        #   文字层（seer_arena_board）早就加了这句，图这边一直没传（交接记的「图页脚还没 epoch」）。
        "epoch": board.get("epoch") or {},
        "coverage": board.get("coverage") or {},
        "suits": board.get("suits") or [],
        "dist": board.get("suit_dist") or [],
        "pets": pets,
        "groups": groups,
        "suit_filter": (suit or "").strip(),
        "uid": None,
        "rows": [],
    })


def _pet_names_in_db(data_dir: str, ids) -> dict[int, str]:
    """精灵 id → 名字。读 seerapi.sqlite（在兄弟插件目录里），取不到就返回空 —— 不编名字。"""
    ids = [int(i) for i in ids if i]
    if not ids:
        return {}
    cands = [
        # ★ 2026-11-28：补上「data_dir 就是 plugin_data 根」这条 —— 插件运行时
        #   `self._data_root = get_astrbot_plugin_data_path()` 给的就是根，
        #   原来只试「子目录的兄弟目录」和「data_dir 里直接有」，根传进来两条都落空
        #   → 精灵 id 一个名字都翻不出来，而且**不报错**（只是显示成 id），最难发现。
        Path(data_dir) / "astrbot_plugin_seer_info" / "seerapi.sqlite",
        Path(data_dir).parent / "astrbot_plugin_seer_info" / "seerapi.sqlite",
        Path(data_dir) / "seerapi.sqlite",
    ]
    for p in cands:
        if not p.is_file():
            continue
        try:
            con = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)
            try:
                q = ",".join("?" * len(ids))
                got = dict(con.execute(f"select id, name from pet where id in ({q})", ids))
            finally:
                con.close()
            if got:
                return got
        except sqlite3.Error:
            continue
    return {}


def player_loadouts(data_dir: str, uid: int, days: int = 7,
                    max_pets: int = 16) -> list[dict]:
    """某个米米号近 N 天**用什么打的**：按套装分组，每组带精灵明细（携带口径）。

    ★ 只有归因成功（exact / batch）的对局才进 carry —— unknown 那几局不知道当时带的
      哪 12 只，所以这里的场次合计可能**小于**日战绩里的场次，属正常，不是漏记。

    返回 [{suit, matches, wins, draws, rate, pets:[{id, name, matches, wins, rate}]}]
    """
    p = db_path(data_dir)
    if not p.is_file():
        return []
    con = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)
    try:
        since = int(__import__("time").time()) - int(days) * 86400
        rows = con.execute(
            "select suit_id, suit_name, monster_id, sum(matches), sum(wins),"
            " coalesce(sum(draws),0) from carry where uid = ? and ts >= ?"
            " group by suit_id, suit_name, monster_id"
            " order by sum(matches) desc", (int(uid), since)).fetchall()
    finally:
        con.close()
    if not rows:
        return []
    names = _pet_names_in_db(data_dir, {r[2] for r in rows})

    by_suit: dict = {}
    for sid, sname, mid, m, w, d in rows:
        m = int(m or 0)
        w = int(w or 0)
        d = int(d or 0)
        # 套装这一层用「该套装下最多的那只精灵的场次」代表真实局数：
        # 携带口径下同轮携带的 12 只场次相同，直接 sum 会变成 12 倍。
        g = by_suit.setdefault(sid, {"suit": sname or f"id={sid}", "matches": 0,
                                     "wins": 0, "draws": 0, "pets": []})
        g["matches"] = max(g["matches"], m)
        g["wins"] = max(g["wins"], w)
        g["draws"] = max(g["draws"], d)
        g["pets"].append({"id": mid, "name": names.get(mid, f"ID {mid}"),
                          "matches": m, "wins": w,
                          "rate": eff_rate(w, d, m)})
    out = []
    for g in by_suit.values():
        g["pets"].sort(key=lambda x: (-(x["matches"] or 0), -(x["rate"] or 0)))
        g["pets"] = g["pets"][:max_pets]
        g["rate"] = eff_rate(g["wins"], g["draws"], g["matches"])
        out.append(g)
    out.sort(key=lambda g: -(g["matches"] or 0))
    return out


def lineup_stats(data_dir: str, uid: int, days: int = 30,
                 min_pets: int = 9) -> list[dict]:
    """某号近 N 天**每套 12 格阵容**各多少场、多少胜率（对局口径）。

    ★ `min_pets`（默认 **9**）：阵容**少于这么多格**的批次直接丢掉。
      为什么下限是 9 而不是 12：有人**故意少带**挑战自己 —— 12ban3 后正好能选满
      6 只出战，所以 9 格是合法阵容，不能当脏数据。
      真正要丢的是更少格的那些（6~8 及以下）：号主前一天挂着 PVE 阵容下线，
      监控第一次采到时拿到那套（带不满），于是记成一批「银翼骑士 / 漆黑天使」的对局。
      实测全库：12 格 15149 批（99.7%）、11 格 68、10 格 43、9 格 17，**9 格及以上合计 ~99.9%**；
      8 格及以下合计才 ~180 批，平均每号 1 场出头。
      判据用**格数**而不是套装名：不依赖具体套装（不会腐），也不会误伤真拿银翼打 PVP 的人。
      传 0 = 不过滤（想看原始数据时用）。

    ★ 和 `player_loadouts` 的区别（别混，两个数字本来就不一样）：
      · `player_loadouts` 读 `carry`（携带口径，一只精灵一条），按**套装**分组，
        只含归因成功（exact/batch）的局；**它没有格数信息，过滤不了脏数据**
      · 这里读 `matches`（对局口径，一批一条，自带 lineup），按 **(套装, 12格集合)**
        分组，给的是**整份阵容**的场次；含 unknown 归因的局（只要当时拿到了 lineup）
    ★ 按集合分组、不按 lineup 字符串：12 格的返回顺序不保证稳定，字符串比会拆成两行。

    返回 [{suit, suit_id, total, wins, draws, rate, lineup:[{id,name}], added, suit_changed}]
    """
    p = db_path(data_dir)
    if not p.is_file():
        return []
    con = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)
    try:
        since = int(time.time()) - int(days) * 86400
        rows = con.execute(
            "select suit_id, suit_name, lineup, n_match, n_win, kind, ts"
            " from matches where uid=? and ts>=? and kind in ('normal','multi','draw')"
            " order by ts", (int(uid), since)).fetchall()
        # ★ 2026-12-01：冷门套装名单 —— 判据是**全库每号平均场次 < 2**。
        #   实测断层很明显：真在用的套装 17~136 场/号（晨曦 40.2 / 影翼 40.0 /
        #   圣芒 135.7 / 胜天 37.0），而银翼 1.58 / 漆黑 1.43 / 天人 1.14 —— 中间是空的。
        #   那些多是号主挂着 PVE 装备下线、监控第一次采到时记录的。
        #   对冷门套装**额外要求该号这套阵容超过 5 场**才计入（鱼片口径）：
        #   实测确实有真打的（有号银翼 14 场、另一个号漆黑 8 场），别一刀切。
        cold: set[int] = set()
        for sid, n_all, u_all in con.execute(
                "select suit_id, sum(n_match), count(distinct uid) from matches"
                " where kind in ('normal','multi','draw') group by suit_id"):
            if sid is None:          # 有记录没有套装 id，跳过（别 int(None)）
                continue
            if int(u_all or 0) and int(n_all or 0) / int(u_all) < 2:
                cold.add(int(sid))
    finally:
        con.close()
    if not rows:
        return []

    import json as _json
    agg: dict[tuple, dict] = {}
    dropped = 0
    for suit_id, suit_name, lineup_json, n_match, n_win, kind, _ts in rows:
        try:
            ids = [int(x) for x in _json.loads(lineup_json or "[]")]
        except (ValueError, TypeError):
            ids = []
        if not ids:
            continue                      # 没有阵容就归不了组
        if min_pets and len(ids) < int(min_pets):
            dropped += 1                  # 不满格 = 非 PVP 阵容（PVE 下线时采到的），丢
            continue
        key = (suit_id, frozenset(ids))
        slot = agg.setdefault(key, {"suit": suit_name or f"id={suit_id}", "suit_id": suit_id,
                                    "order": ids, "total": 0, "wins": 0, "draws": 0})
        slot["order"] = ids               # 用最近一次的原始顺序
        slot["suit"] = suit_name or slot["suit"]
        slot["total"] += int(n_match or 0)
        slot["wins"] += int(n_win or 0)
        if kind == "draw":
            slot["draws"] += 1

    names = _pet_names_in_db(data_dir, {i for s in agg.values() for i in s["order"]})
    out = []
    for s in agg.values():
        s["rate"] = eff_rate(s["wins"], s["draws"], s["total"])
        s["lineup"] = [{"id": i, "name": names.get(i, f"ID {i}")} for i in s["order"]]
        out.append(s)

    # 冷门套装再设一道门槛：**这套阵容不超过 5 场就不计入**。
    # 依据：冷门套装的记录多是偶发采到的 PVE 状态（每号 1.x 场），但确实有真打的
    # （有号银翼 14 场、另一个号漆黑 8 场），所以只砍 5 场及以下的。
    if cold:
        out = [s for s in out if int(s["suit_id"]) not in cold or s["total"] > 5]

    out.sort(key=lambda x: -(x["total"] or 0))
    # ★ 2026-12-01：给每套标出「相对上一套换进来的精灵」——不然 10 套看下去一片相似，
    #   看不出他到底换过谁。
    #   ★ 只在**同一套装**的相邻两套之间比：跨套装（影翼 → 圣芒）本来就该整队换，
    #     逐只标会一次绿 8 只，反而更乱。第一套没有"上一套"，不标。
    prev: dict | None = None
    for s in out:
        if prev is None or prev["suit_id"] != s["suit_id"]:
            s["added"] = []
            s["suit_changed"] = prev is not None
        else:
            before = set(prev["order"])
            s["added"] = [i for i in s["order"] if i not in before]
            s["suit_changed"] = False
        prev = s
    return out


def pet_users(data_dir: str, pet_id: int, days: int = 30,
              limit: int = 10) -> dict:
    """某只精灵：**哪些号在带、各多少场、给一套参考阵容**（2026-12-02 加，鱼片需求）。

    返回 dict：
        pet_id / total_matches / player_count
        players      [{uid, matches, wins, draws, rate, suit}]  按场次降序
        too_popular  人数 > limit 时为 True（图就不出了，让 bot 说"太热门"）
        best         {uid, matches, wins, draws, rate, suit, lineup:[{id,name}]} | None
                     优先「>15 局且胜率>60%」，没有就按 (场次, 胜率) 综合挑相对最好的

    ★ 口径：人数/场次走 `carry`（携带口径，只含归因成功的局）；参考阵容走 `matches`
      （对局口径，取那几批的 lineup）—— 两边场次会差几场，正常。
    ★ 只返回前 `limit` 个号：这是给「冷门精灵」查的，热门的（如镇世·乔特鲁德 305 人）
      应该直接告诉群友"太热门，查不过来"，而不是画 300 行。
    """
    p = db_path(data_dir)
    if not p.is_file():
        return {"pet_id": pet_id, "error": "库不存在"}
    con = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)
    try:
        since = int(time.time()) - int(days) * 86400
        rows = con.execute(
            "select uid, suit_name, sum(matches) m, sum(wins) w,"
            " coalesce(sum(draws),0) d from carry"
            " where monster_id=? and ts>=? group by uid, suit_id"
            " order by m desc", (int(pet_id), since)).fetchall()
    finally:
        con.close()
    if not rows:
        # ★ 2026-12-02（二十二号鱼）：**carry 空 ≠ 这只精灵从没被人带过**。
        #   群友「临时换一只进来玩几局」这种整活，前后两批快照的阵容不一致 →
        #   arena_monitor.attribution() 判 unknown → 那几局**不进 carry**（口径保护：
        #   不确定就别乱归因，别污染精灵胜率）。但 matches 里记了那批阵容，查得到。
        #   实测案例：帕拉莫(3974) 被 bot 回「没数据」，而 matches 有 1 批 / 1 号 / 1 场。
        #   所以这里补一层回退：把「带了但归因不到」和「真没人带」区分开。
        con = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)
        try:
            batches, uids, msum = con.execute(
                "select count(*), count(distinct uid), coalesce(sum(n_match),0) from matches"
                " where ts>=? and kind in ('normal','multi','draw')"
                " and exists (select 1 from json_each(matches.lineup) where json_each.value=?)",
                (since, int(pet_id))).fetchone()
            # ★ 每个号**各取最近一批**（不是只取全局最近一批）：群友说「好几个人都带过」，
            #   那就得把每个号都列出来，只给一个人会被当成「就他自己」。
            last = con.execute(
                "select uid, lineup, n_match from ("
                "  select uid, lineup, n_match, ts, row_number() over"
                "    (partition by uid order by ts desc) rn"
                "  from matches where ts>=? and kind in ('normal','multi','draw')"
                "   and exists (select 1 from json_each(matches.lineup)"
                "               where json_each.value=?)"
                ") where rn=1 order by ts desc limit 8", (since, int(pet_id))).fetchall()
        finally:
            con.close()
        out = {"pet_id": pet_id, "players": [], "total_matches": 0,
               "player_count": 0, "too_popular": False, "best": None}
        if batches:
            out.update({"lineup_only": True,
                        "lineup_uids": int(uids or 0),
                        "lineup_batches": int(batches or 0),
                        "lineup_matches": int(msum or 0)})
            examples = []
            for uid_, lin, nm in last:
                ids = [int(i) for i in json.loads(lin or "[]")]
                names = _pet_names_in_db(data_dir, set(ids))
                examples.append({
                    "uid": int(uid_),
                    "matches": int(nm or 0),
                    "lineup": [{"id": i, "name": names.get(i, f"ID {i}")} for i in ids],
                })
            if examples:
                out["lineup_examples"] = examples
                out["lineup_example"] = examples[0]     # 兼容只读一个的调用方
        return out

    players = []
    for uid, suit, m, w, d in rows:
        m, w, d = int(m or 0), int(w or 0), int(d or 0)
        players.append({
            "uid": int(uid), "suit": suit or "-", "matches": m, "wins": w, "draws": d,
            "rate": eff_rate(w, d, m),
        })
    n_uid = len({x["uid"] for x in players})
    out = {
        "pet_id": pet_id,
        "players": players[:limit],
        "total_matches": sum(x["matches"] for x in players),
        "player_count": n_uid,
        "too_popular": n_uid > limit,
        "best": None,
    }

    # ── 挑参考阵容：从 matches 里取"带这只精灵的那几批"的 lineup ──
    con = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)
    try:
        mrows = con.execute(
            "select uid, suit_name, lineup, n_match, n_win, kind from matches"
            " where ts>=? and kind in ('normal','multi','draw')"
            " and exists (select 1 from json_each(matches.lineup) where json_each.value=?)",
            (since, int(pet_id))).fetchall()
    finally:
        con.close()
    import json as _json
    agg: dict[tuple, dict] = {}
    for uid, suit, lineup_json, nm, nw, kind in mrows:
        try:
            ids = [int(x) for x in _json.loads(lineup_json or "[]")]
        except (ValueError, TypeError):
            continue
        if len(ids) < 9 or int(pet_id) not in ids:
            continue
        key = (int(uid), frozenset(ids))
        slot = agg.setdefault(key, {"uid": int(uid), "suit": suit or "-", "order": ids,
                                    "total": 0, "wins": 0, "draws": 0})
        slot["order"] = ids
        slot["total"] += int(nm or 0)
        slot["wins"] += int(nw or 0)
        if kind == "draw":
            slot["draws"] += 1
    if agg:
        cands = list(agg.values())
        for c in cands:
            c["rate"] = (eff_rate(c["wins"], c["draws"], c["total"])
                         if c["total"] else 0.0)
        # 优先「>15 局 且 胜率 >60%」；有多个就取场次最多的
        good = [c for c in cands if c["total"] > 15 and (c["rate"] or 0) > 60]
        if good:
            best = max(good, key=lambda c: c["total"])
            best["why"] = "样本足（>15 局）且胜率 >60%"
        else:
            # 没有达标的：**胜率优先、场次次之**。
            # ★ 别用「场次优先」——实测南霜那号会出现「9 局 27.8%」压过「3 局 66.7%」，
            #   推荐一套一直输的阵容没有意义。
            best = max(cands, key=lambda c: ((c["rate"] or 0), c["total"]))
            best["why"] = "没有「>15 局且胜率>60%」的样本，这是相对最好的一套（样本偏少，仅供参考）"
        names = _pet_names_in_db(data_dir, set(best["order"]))
        best["lineup"] = [{"id": i, "name": names.get(i, f"ID {i}")} for i in best["order"]]
        best["rate"] = eff_rate(best["wins"], best["draws"], best["total"])
        out["best"] = best
    return out


async def render_lineup(uid: int, rows: list[dict], days: int = 30) -> bytes:
    """阵容统计卡：每套 12 格一张卡（4×3 网格），出图。

    ★ 版式刻意跟小苍星那张分开：他是 12 只挤一行、名字 id 混排，扫不动。
      这里胜率放 22px 大字、每套独立卡片、12 只排 4×3，一眼能对比。
    """
    tot = sum(r["total"] for r in rows)
    shown = rows[:10]          # 23 套全画出来图有 4000px 高，QQ 里翻不动；只画前 10
    return await _render({
        "mode": "lineup",
        "title": f"{uid} 阵容统计（近 {days} 天）",
        "generated_at": "",
        "coverage": {},
        "suits": [],
        "dist": [],
        "pets": [],
        "groups": [],
        "loadouts": [],
        "lineups": shown,
        "suit_shown": len(shown),
        "suit_total": len(rows),
        "uid": uid,
        "rows": [],
        "totals": {"matches": tot},
    })


async def render_pet_users(pet_name: str, data: dict, best_nick: str = "") -> bytes:
    """单只精灵「谁在玩」卡（2026-12-02 加）。

    版式：左上角大字是「N 个号在带」，下面是号/场次/胜率表（≤10 行），
    再下面一张「参考阵容」卡（12 只 4×3 网格）—— 复用阵容卡那套网格样式。
    """
    return await _render({
        "mode": "pet_users",
        "title": f"{pet_name} —— 谁在玩",
        "generated_at": "",
        "coverage": {},
        "suits": [],
        "dist": [],
        "pets": [],
        "groups": [],
        "loadouts": [],
        "lineups": [],
        "rows": [],
        "totals": {},
        "pu": data,
        "best_nick": best_nick,
    })


async def render_player(uid: int, rows: list[dict],
                        loadouts: list[dict] | None = None,
                        days: int | None = None) -> bytes:
    """单个米米号近 N 天日战绩 + **战力曲线** + 阵容，出图。

    曲线（2026-12-09 加）：几何由 `arena_curve.build_curve` 算，模板画 SVG。
    **数据源就是这批 rows** —— 图上每个点的星数、表里每行的场次胜场完全同源，
    不会再出现"图说 356 局、表说别的"这种口径打架。
    一天都没有分数（老数据）时 `curve["ok"]` 为 False，模板自动退回纯表格。
    """
    tot_m = sum(r["matches"] for r in rows)
    tot_w = sum(r["wins"] for r in rows)
    tot_d = sum(r["draws"] for r in rows)
    return await _render({
        "mode": "player",
        "title": f"{uid} 近期战绩",
        "generated_at": "",
        "coverage": {},
        "suits": [],
        "dist": [],
        "pets": [],
        "groups": [],
        "loadouts": loadouts or [],
        "uid": uid,
        "rows": rows,
        "days": days,
        "curve": build_curve(uid, rows),
        "totals": {"matches": tot_m, "wins": tot_w, "draws": tot_d,
                   "rate": eff_rate(tot_w, tot_d, tot_m)},
    })
