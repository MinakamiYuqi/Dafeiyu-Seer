# -*- coding: utf-8 -*-
"""巅峰圣战投票查询：游戏协议 cmd 4481 的封装 + 期次自动探测。

协议来源：Murmansk5000/IronsBot 的 headless_seer（逆向，已公开）
    cmd 4481 GET_DAILY_RANK_INFO
    body = DailyRankParam(key, sub_key, start, end)  → 4 个 u32 大端
    key=191 限制池（限2）取前 20
    key=192 准限制池（限3）取前 30
    响应 = u32 count + count × (u32 精灵id + i32 票数 + 16B 占位)

2026-11-14 实测记录（这些是判断「哪一期投了哪个池」的依据）：
    20261030 期 → key=191 有数据（20 条），key=192 空
    20261106 期 → key=192 有数据（30 条），key=191 空
    20261009 期 → key=192 有数据（30 条）
    sub_key=0   → 一律空（服务端不给默认期次）
    → **限2 和限3 是交替投票的**，一期只投一个池。

期次格式：每期 8 位数字（20261030 = 2026-10-30），按周更新。
"""
from __future__ import annotations

import asyncio
import datetime as _dt
import logging
import struct

logger = logging.getLogger(__name__)

# 池子 → (标签, 取前几条)
VOTE_KEYS: dict[int, tuple[str, int]] = {
    191: ("限制池（限2）", 19),
    192: ("准限制池（限3）", 29),
}

# 探测候选期次的回溯周数（每期一周，回看 12 周够用）
_PROBE_WEEKS = 12


def _candidates(today: _dt.date | None = None) -> list[int]:
    """生成候选期次：从今天往前推，每周一个，周五起算。

    游戏的周更一般在周五，期次号就是那一天。多往前推几周容错。
    """
    base = today or _dt.date.today()
    # 找最近的周五（weekday: 周一=0 … 周五=4）
    offset = (base.weekday() - 4) % 7
    friday = base - _dt.timedelta(days=offset)
    out: list[int] = []
    for i in range(_PROBE_WEEKS):
        d = friday - _dt.timedelta(weeks=i)
        out.append(int(d.strftime("%Y%m%d")))
    return out


_NAME_CACHE: dict[int, str] = {}


def pet_names() -> dict[int, str]:
    """精灵 id → 名字。查 seerapi.pet，回落手册 pets.db。

    进程内缓存一次，数据变了（mtime 变）也不重载 —— 名字表基本不动。
    """
    global _NAME_CACHE
    if _NAME_CACHE:
        return _NAME_CACHE
    import sqlite3
    from pathlib import Path
    here = Path(__file__).resolve()
    # .../core/data/plugins/astrbot_plugin_seer_expert/seer_vote.py
    #   parents[0]=插件目录  [1]=plugins  [2]=data ← 这层
    data_dir = here.parents[2] / "plugin_data"
    for db, sql in (
        (data_dir / "astrbot_plugin_seer_info" / "seerapi.sqlite", "select id, name from pet"),
        (data_dir / "astrbot_plugin_seer_expert" / "manual_db" / "pets.db", "select ID, Name from pets"),
    ):
        if not db.is_file():
            continue
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=3)
            for pid, nm in con.execute(sql):
                _NAME_CACHE.setdefault(int(pid), str(nm))
            con.close()
        except sqlite3.Error:
            continue
    return _NAME_CACHE


def _parse_rank_list(body: bytes, names: dict[int, str]) -> list[dict]:
    """解 DailyRankList → [{id, name, score}]。"""
    if len(body) < 4:
        return []
    count = struct.unpack(">I", body[:4])[0]
    off = 4
    out = []
    for _ in range(min(count, 200)):
        if off + 24 > len(body):
            break
        pid = struct.unpack(">I", body[off:off + 4])[0]
        score = struct.unpack(">i", body[off + 4:off + 8])[0]
        out.append({"id": pid, "name": names.get(pid, ""), "score": score})
        off += 24
    return out


def _raw_query(account: str, password: str, key: int, sub_key: int) -> bytes:
    """发一次 4481，返回原始 body（空 bytes = 没回包或空结果）。"""
    from .seer_pvp import _import_headless

    h = _import_headless()
    label, end = VOTE_KEYS.get(key, ("未知池", 19))
    sock = None
    try:
        sock, ser, uid = h.login(account, password)
        body = struct.pack(">IIII", key, sub_key, 0, end)
        sock.sendall(h.pack(4481, uid, body, ser))
        # 收包：headless 的 recv_one 返回 (cmd_id, result, body)
        sock.settimeout(3.0)
        for _ in range(40):
            pkt = h.recv_one(sock)
            if pkt is None:
                break
            cmd, _result, rbody = pkt
            if cmd == 4481:
                return rbody
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass
    return b""


def query_vote_sync(key: int, sub_key: int = 0, *, account: str | None = None,
                    password: str | None = None, names: dict[int, str] | None = None) -> dict:
    """同步查一期投票榜。

    返回 {"key", "label", "sub_key", "rows", "error"}。
    rows 为空且 error 为 None 表示「这一期没有数据」（正常情况，不是错误）。
    """
    from .seer_pvp import _creds

    label = VOTE_KEYS.get(key, (f"key={key}", 19))[0]
    out: dict = {
        "key": key, "label": label, "sub_key": int(sub_key),
        "rows": [], "error": None,
    }
    acct, pwd = _creds(account, password)
    if not acct or not pwd:
        out["error"] = "缺服务账号（seer_account / seer_password 未配置）"
        return out
    try:
        body = _raw_query(acct, pwd, key, int(sub_key))
    except Exception as exc:  # noqa: BLE001
        logger.warning("[vote] 查询失败 key=%s sub=%s: %s", key, sub_key, exc)
        out["error"] = f"{type(exc).__name__}: {exc}"
        return out
    out["rows"] = _parse_rank_list(body, names if names is not None else pet_names())
    return out


def probe_latest_sync(key: int, *, account: str | None = None,
                      password: str | None = None,
                      names: dict[int, str] | None = None) -> dict:
    """自动找「最近一期这个池子有投票数据」的期次。

    服务端 sub_key=0 不给默认期次，只能挨个试。每试一次要重新登录（约 0.9s），
    所以这里**一次登录把候选期次全试完**，别每期都登录一次。
    """
    from .seer_pvp import _creds, _import_headless

    label = VOTE_KEYS.get(key, (f"key={key}", 19))[0]
    out: dict = {
        "key": key, "label": label, "sub_key": 0,
        "rows": [], "error": None, "tried": [],
        # ★ 2026-12-04 起 `current_open` **不再当判据用**（它只表示「第一个候选期次有没有数据」，
        #   而服务端常常晚一期才建新期次，这个 False 并不代表"投票没开"）。
        #   判断「哪个池在投」改用 analyse_pools_sync（票数分化度 + 快照对比）。
        "current_open": False,
        "current_period": 0,
    }
    acct, pwd = _creds(account, password)
    if not acct or not pwd:
        out["error"] = "缺服务账号（seer_account / seer_password 未配置）"
        return out

    try:
        h = _import_headless()
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"headless 不可用：{exc}"
        return out

    sock = None
    try:
        sock, ser, uid = h.login(acct, pwd)
        sock.settimeout(3.0)
        _cands = _candidates()
        out["current_period"] = _cands[0] if _cands else 0
        for _idx, sk in enumerate(_cands):
            body = struct.pack(">IIII", key, sk, 0, VOTE_KEYS.get(key, ("", 19))[1])
            try:
                sock.sendall(h.pack(4481, uid, body, ser))
            except Exception:
                break
            got = b""
            for _ in range(40):
                try:
                    pkt = h.recv_one(sock)
                except Exception:
                    break
                if pkt is None:
                    break
                cmd, _r, rbody = pkt
                if cmd == 4481:
                    got = rbody
                    break
            rows = _parse_rank_list(got, names if names is not None else pet_names())
            out["tried"].append({"sub_key": sk, "count": len(rows)})
            if _idx == 0:
                out["current_open"] = bool(rows)
            if rows:
                out["sub_key"] = sk
                out["rows"] = rows
                return out
    except Exception as exc:  # noqa: BLE001
        logger.warning("[vote] 探测失败 key=%s: %s", key, exc)
        out["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass
    return out


def _fmt_period(sub_key: int) -> str:
    s = str(sub_key or "")
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return s or "未标注"


# ── 本期窗口：按官方节奏算，不靠接口（接口里根本没有时间字段）────────────
# ★ 2026-12-10（鱼片给游戏内界面截图核对）：
#     限制级   11月27日12点 ~ 12月3日0点     → 11-27 是周五
#     准限制级 12月4日12点 ~ 12月10日0点
#   即 **周五 12:00 开，到下周四 00:00 关**（5.5 天），剩下 1.5 天结算 + 周更。
#   两池共用同一个 sub_key（12-04 那期界面发的仍然是 20261127），
#   所以 sub_key 是「这一轮的起点」，不是「每周换一个」——
#   限2 占它自己那周，限3 顺延一周。
VOTE_OPEN_HOUR = 12


def vote_window(key: int, sub_key: int, now: _dt.datetime | None = None) -> dict | None:
    """按官方节奏推算某一期的起止时刻。

    Args:
        key: 191（限制级）/ 192（准限制级）。
        sub_key: 这一轮的起点（那一轮的**第一个周五**，如 20261127）。
        now: 当前时刻（测试用）；None 取系统时间。

    Returns:
        dict：start / end（datetime）、state（upcoming·open·closed）、left（剩余，仅 open）
        形状不对（不是 8 位日期、或者那天不是周五）就返回 None —— **不硬算**，
        宁可图上不显示时间，也别印一个错的时间上去。
    """
    s = str(sub_key or "").strip()
    if len(s) != 8 or not s.isdigit():
        return None
    try:
        d0 = _dt.date(int(s[:4]), int(s[4:6]), int(s[6:8]))
    except ValueError:
        return None
    if d0.weekday() != 4:          # 4 = 周五；sub_key 不是周五说明我们对它的理解错了
        return None
    base = d0 + _dt.timedelta(days=0 if int(key) == 191 else 7)
    start = _dt.datetime.combine(base, _dt.time(VOTE_OPEN_HOUR, 0))
    end = _dt.datetime.combine(base + _dt.timedelta(days=6), _dt.time(0, 0))

    now = now or _dt.datetime.now()
    if now < start:
        state = "upcoming"
    elif now <= end:
        state = "open"
    else:
        state = "closed"
    return {"start": start, "end": end, "state": state,
            "left": (end - now) if state == "open" else None}


def fmt_window(win: dict | None, *, short: bool = True) -> str:
    """窗口 → 一行字。``short`` 省掉年份（图上够用）。

    ★ 只有「进行中」才带倒计时，「还没开始」也直说；**「已结束」故意不写** ——
      服务端常常晚一期才建新期次号，万一新一期已经在投、而我们查到的还是旧 key，
      写上「已结束」就是假消息（2026-12-04 已经为「投票还没开始」踩过一次同类坑）。
      只报区间，让群友自己看时间。
    """
    if not win:
        return ""
    fmt = "%m-%d %H:%M" if short else "%Y-%m-%d %H:%M"
    s = win["start"].strftime(fmt)
    e = win["end"].strftime(fmt)
    if win["state"] == "open":
        sec = int(win["left"].total_seconds())
        h, m = sec // 3600, sec % 3600 // 60
        if h and m:
            tail = f"还剩 {h} 小时 {m} 分"
        elif h:
            tail = f"还剩 {h} 小时"
        else:
            tail = f"还剩 {max(m, 1)} 分"
        return f"{s} ~ {e}（{tail}）"
    if win["state"] == "upcoming":
        return f"{s} ~ {e}（还没开始）"
    return f"{s} ~ {e}"


def format_vote(data: dict, *, limit: int = 20) -> str:
    """投票榜文字版（不看图也能读）。"""
    if data.get("error"):
        return f"查 {data.get('label', '')} 投票失败：{data['error']}"
    rows = data.get("rows") or []
    if not rows:
        tried = data.get("tried") or []
        note = f"（试了 {len(tried)} 个期次）" if tried else ""
        return (
            f"{data.get('label', '')} 投票榜目前没有数据{note}。\n"
            "两说：可能服务端这一期还没建，也可能是账号/接口临时异常 —— 过一会儿再试一次。"
        )
    lines = [
        f"{data['label']} 投票榜 · {_fmt_period(data.get('sub_key'))} 期"
        f"（共 {len(rows)} 项）"
    ]
    # 窗口时间（2026-12-10）：图上的小字缩放后读不出来，文字版必须带上
    if data.get("window_text"):
        lines.append(f"投票窗口 {data['window_text']}")
    # ★ 2026-12-04（二十二号鱼）：**别断言「投票还没开始」**。
    #   实测：日历上「最近的周五」是 12-04，但服务端那一期 0 条、11-27 期有数据。
    #   原代码据此判 current_open=False 并输出「当期投票还没开始」，而群友那边限三投票
    #   **当天就已经在投了**（数据就挂在 11-27 这一期下）→ 说"还没开始"是假消息。
    #   现在只陈述事实：命中的是哪一期、服务端最新到哪一期，不下"开没开"的结论。
    hit = data.get("sub_key") or 0
    latest = data.get("current_period") or 0
    if hit and latest and hit != latest:
        lines.append(
            f"（服务端当前能查到的最新一期是 {_fmt_period(hit)}；"
            f"{_fmt_period(latest)} 那一期还没有数据返回 —— 新旧不一定是没开，"
            f"服务端常常晚一期才建。）"
        )
    for i, r in enumerate(rows[:limit], 1):
        nm = r.get("name") or f"#{r.get('id')}"
        lines.append(f"{i:>2}. {nm} {r.get('score')} 票")
    if len(rows) > limit:
        lines.append(f"…另有 {len(rows) - limit} 项")
    return "\n".join(lines)


# ── 双池分析：这一期到底在投哪个池 ────────────────────────────────────────
# ★ 2026-12-04（二十二号鱼）：群友反馈两点 ——
#   ① 限三投票当天开始了，但问「投票」默认还是出限二；
#   ② 问「限三投票」数据是对的，可工具嘴上说「是 27 号的旧数据，投票还没开始」。
#   ②是假消息：数据就是当期在投的。实测（2026-12-04 22:24，sub_key=20261127）：
#       key=191 限2：20 条，579/578/578/578/578 —— 几乎全同票（≠ 官方抹平，见下面的纠正）
#       key=192 限3：30 条，567/518/503/…        —— **梯度明显 = 正在投**
#   「一期只投一个池」仍然成立，只是服务端把**上一个池的最终结果**留在同一个期号下，
#   所以光看「有没有数据」分不出谁在投，得看票数是不是还在分化/变化。

#: 票数分散度门槛。**不是「已封盘」判据**，只在「两池都有数据、又没抓到票数变化」时
#: 挑一个更可能是当期在投的（启发式，会错 —— 见 _spread_ratio 的说明）。
SETTLED_SPREAD = 0.05


def _spread_ratio(rows: list[dict]) -> float:
    """票数分散度 = (第1名 - 第5名) / 第1名。

    **只描述分布形状，不能反推「投票结没结束」** —— 2026-12-10 鱼片纠正过：
    票数挤成一团是**玩家集中投「让自己讨厌的精灵进去」**（限制池本质是 ban 位），
    大家盯同一批目标、抢得凶，**不是官方封盘后把票数抹平**。所以：
      · 齐平（接近 0）→ 目标集中、竞争激烈
      · 拉开          → 票分散在更多目标上
    两种都可能出现在「正在投」的一期里。真正的进度信号只有「票数有没有变」。
    """
    scores = sorted((int(r.get("score") or 0) for r in rows), reverse=True)
    if len(scores) < 5 or scores[0] <= 0:
        return 0.0
    return (scores[0] - scores[4]) / scores[0]


def _vote_snap_path():
    """快照文件位置：**只在运行时布局（plugin_data）落盘**。

    开发态（直接跑工作区代码）返回 None —— 免得在工作区插件目录里长出一个
    vote_snap.json，被 sync 当成插件文件带到实例去。
    """
    from pathlib import Path
    here = Path(__file__).resolve()
    pdata = here.parents[2] / "plugin_data" / "astrbot_plugin_seer_expert"
    if pdata.is_dir():
        return pdata / "vote_snap.json"
    return None


def _load_snap() -> dict:
    import json
    p = _vote_snap_path()
    if not p or not p.is_file():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_snap(snap: dict) -> None:
    import json
    p = _vote_snap_path()
    if not p:
        return
    try:
        p.write_text(json.dumps(snap, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def analyse_pools_sync(*, account: str | None = None, password: str | None = None,
                       names: dict[int, str] | None = None) -> dict:
    """两个池都探一遍，判断这一期哪个池在投。

    判据按可靠性排序：
      ⓪ **时间窗口** —— 官方节奏算出来的起止（`vote_window`），现在落在里面就是它（最硬）。
         「过没过」直接比时间，不用看票数长什么样。
      ① **票数快照对比** —— 和上次查询比，票数变了 = 那个池在投（观测，硬）。
         窗口算不出来时靠它；也算不出来就是「新一期开了但服务端还没换 sub_key」。
      ② **全过期且票数没动** → `basis="closed"`：现在根本不在投票时间，
         给最近结束的那期，并在 why 里说清楚（别硬挑一个说是「在投」）。
      ③ **票数分散度** —— 只描述形状（齐平=目标集中抢得凶），**不能**当「在投/已结束」的判据；
         仅在前面都判不出来时兜底挑一个，why 里说明是推测
      ④ 还平手就按「限3 是新池」优先

    返回::

        {"period": 20261127,
         "pools": {"191": {...}, "192": {...}},
         "active": 192, "basis": "window|snap|closed|spread|fallback|only|none",
         "why": "..."}
    """
    out: dict = {"period": 0, "pools": {}, "active": 0, "basis": "none", "why": ""}
    snap = _load_snap()
    new_snap: dict = {}
    for key in VOTE_KEYS:
        d = probe_latest_sync(key, account=account, password=password, names=names)
        rows = d.get("rows") or []
        sub = int(d.get("sub_key") or 0)
        out["pools"][str(key)] = {
            "key": key,
            "label": VOTE_KEYS[key][0],
            "sub_key": sub,
            "count": len(rows),
            "top": int(rows[0].get("score") or 0) if rows else 0,
            "spread": round(_spread_ratio(rows), 4),
            "rows": rows,
            "error": d.get("error"),
        }
        if rows:
            out["period"] = max(out["period"], sub)
            new_snap[str(key)] = {
                "period": sub,
                "scores": {str(r.get("id")): int(r.get("score") or 0) for r in rows},
            }

    have = [k for k, p in out["pools"].items() if p["count"]]
    if not have:
        out["why"] = "两个池都没数据"
        return out
    if len(have) == 1:
        out["active"] = int(have[0])
        out["basis"] = "only"
        out["why"] = "只有一个池有数据"
        _save_snap(new_snap)
        return out

    # ⓪ 时间窗口（最硬）：官方节奏算得出、而且现在正落在里面 → 不用猜
    #   2026-12-10 鱼片一句点破：起止时间既然定死了，「现在过没过」直接比时间就行，
    #   比 spread（形状）和 snap（要两次查询）都硬。所以它排在最前面。
    #   算不出来（sub_key 不是周五）就跳过，接着走后面那几条启发式。
    wins = {k: vote_window(int(k), out["pools"][k]["sub_key"]) for k in have}
    open_now = [k for k in have if wins[k] and wins[k]["state"] == "open"]
    if len(open_now) == 1:
        out["active"] = int(open_now[0])
        out["basis"] = "window"
        out["why"] = "按官方节奏，这个池的投票窗口现在正开着"
        _save_snap(new_snap)
        return out

    # ① 快照对比：同一期次里票数有变化 = 在投
    moving = []
    for k in have:
        old = (snap or {}).get(k) or {}
        cur = new_snap.get(k) or {}
        if old.get("period") == cur.get("period") and old.get("scores") != cur.get("scores"):
            moving.append(k)
    _save_snap(new_snap)
    if len(moving) == 1:
        out["active"] = int(moving[0])
        out["basis"] = "snap"
        out["why"] = "和上次查询比，只有这个池的票数在变"
        return out

    # ② 窗口都算得出来、且全过期，票数也没动 → 现在根本不在投票时间
    #   这时候「挑一个池」其实是误导，直接说实话：给最近结束的那期，标明不在投。
    computed = [k for k in have if wins[k]]
    if computed and all(wins[k]["state"] != "open" for k in computed):
        k = max(computed, key=lambda x: wins[x]["end"])
        out["active"] = int(k)
        out["basis"] = "closed"
        out["why"] = ("两个池的投票窗口都已经过了，现在不在投票时间；"
                      f"给的是最近一期（窗口到 {wins[k]['end'].strftime('%m-%d %H:%M')}）")
        return out

    # ③ 分散度：梯度大的是在投的
    loose = [k for k in have
             if out["pools"][k]["spread"] >= SETTLED_SPREAD]
    if len(loose) == 1:
        k = loose[0]
        out["active"] = int(k)
        out["basis"] = "spread"
        # ★ 2026-12-10：原来写「这个池票数**还在**分化」—— 错。
        #   spread 是**分布形状**（前 5 名极差占榜首的比例），不是变化量。
        #   投票入口关了以后票数就不再动，但梯度照样在（没有任何官方行为会抹平它），
        #   所以「还在分化」会把人误导成「还有人在投」。只描述形状，不说进行时。
        out["why"] = (f"这个池票数有梯度（前5名极差 {out['pools'][k]['spread'] * 100:.0f}%），"
                      "另一个池票数更集中（目标不同，不代表它已结束）")
        # 有旧快照可比、且两个池的票数都没动 → 补一句事实，别让人以为在涨
        if snap and not moving:
            out["why"] += "；不过两次查询之间票数没有变化"
        return out

    # ④ 兜底：分散度大的那个；平手取限3（新池先开）
    ranked = sorted(have, key=lambda k: (-out["pools"][k]["spread"], -int(k)))
    out["active"] = int(ranked[0])
    out["basis"] = "fallback"
    out["why"] = "两个池都判断不出明显在投，按票数分散度取大的（平手优先限3）"
    return out


async def analyse_pools(**kw) -> dict:
    return await asyncio.to_thread(analyse_pools_sync, **kw)


async def query_vote(key: int, sub_key: int = 0, **kw) -> dict:
    return await asyncio.to_thread(query_vote_sync, key, sub_key, **kw)

async def probe_latest(key: int, **kw) -> dict:
    return await asyncio.to_thread(probe_latest_sync, key, **kw)
