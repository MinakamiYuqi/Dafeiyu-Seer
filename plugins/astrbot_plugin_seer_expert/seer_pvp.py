# -*- coding: utf-8 -*-
"""赛尔号游戏内数据查询 —— bot 侧两个独立工具。

拆成两个，让 bot 按语义自己选：
    · query_pvp_async(米米号)     → 只查巅峰战绩（cmdId 40002）
    · query_roster_async(米米号)  → 只查 12 只阵容 + 渲染图（cmdId 41635）

两者各自登录一次，互不依赖。**不要合并调用** —— 用户只问胜率时不该拉阵容图。

协议来源
--------
· 40002 USER_FOREVER_VALUE：黑盒抓包实测（_re/无头客户端/无头客户端协议-20261106.md）
· 41635 GET_USER_PET_INFO_BY_ID：反编译 GameLogic.dll（_re/lineup_followup/）

⚠️ 服务账号
  必须专用小号，同一账号只能在线一个，别和自己玩的号共用。
  凭据从 SEER_ACCOUNT / SEER_PASSWORD 环境变量读，不落盘不打日志。
"""
from __future__ import annotations

import asyncio
import os
import shutil
import socket
import struct
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent

# headless.py（无头客户端）的候选位置，按顺序取第一个真有的。
# 【2026-11-06 踩过】原来只写 _HERE.parent/_re/xm —— 在工作区跑 CLI 没事，
# 因为插件目录旁边就是 _re；但部署到运行版以后，插件在
# ...\core\data\plugins\ 底下，那儿根本没有 _re，import 直接炸
# （报错还被 bot 说成「出图模块崩了」）。
_XM_CANDIDATES = [
    _HERE / "_xm",                        # ① 插件自带（随插件一起复制，运行版走这条）
    _HERE.parent / "_re" / "xm",          # ② 开发工作区
]
# ③ 想额外指定一份：设环境变量 SEER_XM_DIR
#   ★ 2026-11-23：这里原来写死了开发机本地路径，已改由环境变量 SEER_XM_DIR 提供。
#     别人机器上必然不存在，虽然会被跳过、无害，但没必要把作者目录结构留在代码里。
_extra_xm = os.environ.get("SEER_XM_DIR", "").strip()
if _extra_xm:
    _XM_CANDIDATES.append(Path(_extra_xm))



def _find_astrbot_instance() -> Path:
    """定位 AstrBot 实例根目录。

    优先级：环境变量 ASTRBOT_INSTANCE / ASTRBOT_ROOT → 从本文件位置向上找。
    找不到时明确报错，而不是悄悄用一条只对某台机器有效的绝对路径。
    """
    for var in ("ASTRBOT_INSTANCE", "ASTRBOT_ROOT"):
        env = os.environ.get(var)
        if env and Path(env).is_dir():
            return Path(env)
    cur = Path(__file__).resolve().parent
    for _ in range(6):
        if (cur / "core" / "data" / "plugin_data").is_dir():
            return cur
        cur = cur.parent
    raise RuntimeError(
        "找不到 AstrBot 实例目录：请设置环境变量 ASTRBOT_INSTANCE 指向实例根路径"
    )

def _find_xm() -> Path | None:
    env = os.environ.get("SEER_XM_DIR")
    if env and (Path(env) / "headless.py").is_file():
        return Path(env)
    for p in _XM_CANDIDATES:
        if (p / "headless.py").is_file():
            return p
    return None


_XM = _find_xm()
if _XM and str(_XM) not in sys.path:
    sys.path.insert(0, str(_XM))


def _import_headless():
    """导入无头客户端，找不到时给出人话报错 + 自愈 login_tail.txt。"""
    try:
        import headless as h
    except ImportError as exc:
        tried = "\n  ".join(str(p) for p in _XM_CANDIDATES)
        raise RuntimeError(
            "找不到 headless.py（无头客户端），查过这些位置：\n  "
            + tried
            + "\n修法：把 _re/xm/headless.py 复制到上面第一个位置，"
              "或设环境变量 SEER_XM_DIR 指向它所在目录。"
        ) from exc

    # headless 把 login_tail.txt 硬编码在 Temp 下，Temp 被清就会哑火。
    # 插件目录里备一份，缺了自动补回去。
    tail = Path(getattr(h, "TAIL_PATH", "") or "")
    if tail.name and not tail.is_file() and _XM:
        src = _XM / "login_tail.txt"
        if src.is_file():
            tail.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, tail)
    return h


_SEERAPI_CACHE: Path | None = None


def _seerapi_path() -> Path:
    """seerapi.sqlite 的绝对路径。

    ★ 惰性求值（2026-11-21 改）：原来这行写在模块顶部，导致任何
      `import seer_pvp`（比如只想测 rank_display 这种纯函数）都会
      因为找不到实例目录而 RuntimeError —— 纯函数被迫绑死运行环境。
    """
    global _SEERAPI_CACHE
    if _SEERAPI_CACHE is None:
        _SEERAPI_CACHE = (_find_astrbot_instance() / "core" / "data" / "plugin_data"
                          / "astrbot_plugin_seer_info" / "seerapi.sqlite")
    return _SEERAPI_CACHE

# ── 常量 ─────────────────────────────────────────────────
PVP_FIELDS = {
    "竞技": {"当前": 124801, "最高": 124802, "胜场": 124804, "总场": 124805},
    "狂野": {"当前": 124791, "最高": 124792, "胜场": 124793, "总场": 124794},
    "专家": {"当前": 129441, "最高": 129443, "胜场": 129446, "总场": 129447},
    "大师": {"当前": 408302, "最高": 408303, "胜场": 408306, "总场": 408307},
}
RANK_NAMES = {0: "学徒", 1: "猛将", 2: "天骄", 3: "王者", 4: "圣皇"}
PACKED_MODES = {"竞技", "狂野", "大师"}

ROSTER_FIELDS = (
    "catchTime", "useFlag", "id", "level", "dv", "nature",
    "hp", "maxHp", "maxhp_adj", "atk", "atk_adj", "sp_atk", "spatk_adj",
    "def", "def_adj", "sp_def", "spdef_adj", "spd", "spd_adj",
)
FLAG_ATTACK = (1, 2)
FLAG_STANDBY = 7

#: 2052 MoreInfo 里 cur_title（当前称号）的字节偏移。
#: 按 IronsBot MoreInfo.unpack 顺序推：user_id(4)+nick(16)+reg_time(4)
#: +is_extreme_nono(1)+pet_all_num/pet_max_lev/total_class_wins/total_achieve
#: /achie_shine/achie_rank 各 4 字节 = 49。
#: ★ 49 是奇数 —— 按「偶数偏移 u16」或「4 字节对齐 u32」扫包会**永远扫不到**，
#:   2026-11-20 之前因此误判成「2052 没有称号字段」。
CUR_TITLE_OFFSET = 49


#: 圣皇段（rk=4）才是「一胜一颗星」；往下是分数制。
STAR_FROM_RANK = 4


def rank_display(rk: int, star: int) -> str:
    """段位展示。★ **单位随段位变**：圣皇用「星」，圣皇以下用「分」。

    2026-11-21 鱼片确认的规则（实测对上了：圣皇 0星 / 宇宙圣皇 161星 / 大师 54分）：

      · 圣皇段：一胜一颗星，所以「星」这个说法只在圣皇以后才成立
      · 圣皇以下：一胜加 3~5 分，是**分数**不是星
      · 学徒 / 猛将：输了不扣分（新手保护），所以这两个段的分只涨不跌
      · 圣皇满 100 星显示「宇宙圣皇」（纯装饰，星数本身可以更大）

    ★ 以前一律输出「X星」，导致低段位显示成「学徒 54星」——那是 54 **分**。
    """
    name = RANK_NAMES.get(rk, f"段位{rk}")
    # 只有「已知段位 + 圣皇以上」才用星；未知段位一律给分，宁保守别乱说
    if rk in RANK_NAMES and rk >= STAR_FROM_RANK:
        if star >= 100:
            name = "宇宙圣皇"
        return f"{name} {star}星"
    return f"{name} {star}分"


def _creds(account: str | None, password: str | None) -> tuple[str, str]:
    a = account or os.environ.get("SEER_ACCOUNT")
    p = password or os.environ.get("SEER_PASSWORD")
    if not a or not p:
        raise RuntimeError("缺服务账号：设 SEER_ACCOUNT / SEER_PASSWORD")
    return a, p


def _u32s(b: bytes) -> list[int]:
    return [struct.unpack(">I", b[i:i + 4])[0] for i in range(0, len(b) - len(b) % 4, 4)]


class _Reader:
    """跨 timeout 保留半包。"""

    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock
        self.buf = bytearray()

    def response(self, wanted: int, timeout: float = 8.0) -> bytes:
        end = time.monotonic() + timeout
        while True:
            while len(self.buf) >= 4:
                n = struct.unpack_from(">I", self.buf)[0]
                if not 17 <= n <= 2_000_000:
                    raise ValueError(f"帧长度非法 {n}")
                if len(self.buf) < n:
                    break
                frame = bytes(self.buf[:n])
                del self.buf[:n]
                cmd = struct.unpack_from(">I", frame, 5)[0]
                if cmd == wanted:
                    return frame[17:]
            left = end - time.monotonic()
            if left <= 0:
                raise TimeoutError(f"等 {wanted} 超时")
            self.sock.settimeout(left)
            try:
                chunk = self.sock.recv(65536)
            except socket.timeout:
                raise TimeoutError(f"等 {wanted} 超时")
            if not chunk:
                raise ConnectionError("服务器断开")
            self.buf.extend(chunk)


def _parse_pvp_value(mode: str, kind: str, raw: int) -> dict:
    if kind in ("胜场", "总场"):
        return {"raw": raw, "text": str(raw)}
    if mode == "专家":
        return {"raw": raw, "text": f"{raw}分"}
    rk, star = raw & 0xFFFF, (raw >> 16) & 0xFFFF
    return {"raw": raw, "rank": rk, "star": star, "text": rank_display(rk, star)}


def _parse_roster(body: bytes) -> dict:
    if len(body) < 8:
        raise ValueError("41635 响应缺头")
    count, header2 = struct.unpack_from(">II", body)
    if count > 1024 or len(body) != 8 + 170 * count:
        raise ValueError(f"41635 长度异常: count={count}, bytes={len(body)}")
    pets = []
    for i in range(count):
        off = 8 + i * 170
        p = dict(zip(ROSTER_FIELDS, struct.unpack_from(">19I", body, off)))
        p["evs"] = list(body[off + 76:off + 82])
        sc = struct.unpack_from(">I", body, off + 82)[0]
        if sc > 5:
            raise ValueError(f"技能数异常 {sc}")
        p["skills"] = [
            dict(zip(("id", "pp"), struct.unpack_from(">II", body, off + 86 + j * 8)))
            for j in range(sc)
        ]
        p["activatedSpecialMoves"] = list(struct.unpack_from(">6I", body, off + 126))
        p["mintmarks"] = list(struct.unpack_from(">3I", body, off + 150))
        p["commonSlotActivated"], p["skinId"] = struct.unpack_from(">II", body, off + 162)
        p["isStarter"] = p["useFlag"] == 2
        # 血量：hp 是当前值（含加成），实际上限 = maxHp + maxhp_adj
        hp_max = p["maxHp"] + p["maxhp_adj"]
        p["hpMax"] = hp_max if hp_max > 0 else p["hp"]
        pets.append(p)
    return {
        "count": count,
        "header2": header2,
        "pets": pets,
        "attack": sorted([p for p in pets if p["useFlag"] in FLAG_ATTACK],
                         key=lambda x: (0 if x["useFlag"] == 2 else 1, x["catchTime"])),
        "standby": sorted([p for p in pets if p["useFlag"] == FLAG_STANDBY],
                          key=lambda x: x["catchTime"]),
        "other": [p for p in pets if p["useFlag"] not in (1, 2, 7)],
    }


def mintmark_count(p: dict) -> int:
    """这只精灵装了几颗刻印。

    ★ 41635 的三个刻印槽给的是**实例 ID**，同一颗宝石可以装在好几个号上，
      反推不出是哪颗刻印（实证文档有更正：实例值高 16 位相同 ≠ 同款）。
      所以只数「非 0 槽位个数」，名字一个字都不许猜。
    """
    return sum(1 for m in (p.get("mintmarks") or []) if int(m or 0))


def _attach_names(roster: dict) -> None:
    """给 roster 里每只补一个 `name` —— 文字回执要能复述「出战/待命是谁」。

    渲染那条路自己走 `_lookup_factory`（还要皮肤资源 + 三层回退），这里只要名字，
    所以单独一条批量 SQL；别为了 12 个名字把整套皮肤链拖起来。
    查不到就不写，`format_roster` 退化成 `#pid`。
    """
    pets = roster.get("pets") or []
    pids = sorted({int(p["id"]) for p in pets if p.get("id")})
    if not pids:
        return
    try:
        import sqlite3
        con = sqlite3.connect(
            "file:" + str(_seerapi_path()).replace("\\", "/") + "?mode=ro", uri=True)
    except Exception:      # noqa: BLE001  定位不到实例/库 → 名字缺失，不影响主流程
        return
    try:
        names: dict[int, str] = {}
        for i in range(0, len(pids), 400):
            chunk = pids[i:i + 400]
            marks = ",".join("?" * len(chunk))
            for pid, nm in con.execute(
                    "select id, name from pet where id in (" + marks + ")", chunk):
                if nm:
                    names[int(pid)] = nm
        for p in pets:
            nm = names.get(int(p["id"]))
            if nm:
                p["name"] = nm
    except Exception:      # noqa: BLE001
        pass
    finally:
        con.close()


# ══════════════════════════════════════════════════════════
# 工具 1：查战绩
# ══════════════════════════════════════════════════════════
def query_pvp_sync(target: int, account: str | None = None,
                   password: str | None = None) -> dict:
    """只查巅峰战绩（16 个字段）。

    返回:
        {"target": 米米号, "queriedAt": ts,
         "pvp": {"竞技": {...}, "狂野": {...}, "专家": {...}, "大师": {...}},
         "error": None}
    """
    account, password = _creds(account, password)
    target = int(target)
    if not 0 < target <= 0xFFFFFFFF:
        raise ValueError("目标米米号必须是无符号 32 位")

    h = _import_headless()

    out: dict = {"target": target, "queriedAt": time.time(), "pvp": {}, "error": None}
    sock = None
    try:
        sock, ser, uid = h.login(account, password)
        reader = _Reader(sock)
        for mode, kinds in PVP_FIELDS.items():
            block: dict = {}
            for kind, fid in kinds.items():
                body = struct.pack(">I", target) + struct.pack(">I", fid)
                sock.sendall(h.pack(40002, uid, body, ser))
                try:
                    u = _u32s(reader.response(40002, timeout=6.0))
                    if u:
                        block[kind] = _parse_pvp_value(mode, kind, u[0])
                except (TimeoutError, ConnectionError):
                    continue
            win = block.get("胜场", {}).get("raw")
            total = block.get("总场", {}).get("raw")
            if win is not None and total:
                block["胜率"] = {"win": win, "total": total,
                                 "text": f"{win}/{total}={win / total * 100:.3f}%"}
            elif total == 0:
                block["胜率"] = {"win": 0, "total": 0, "text": "当前赛季未参赛"}
            out["pvp"][mode] = block
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {e}"
    finally:
        if sock:
            try:
                sock.close()
            except Exception:
                pass
    return out


async def query_pvp_async(target: int, account: str | None = None,
                          password: str | None = None) -> dict:
    return await asyncio.to_thread(query_pvp_sync, target, account, password)


def format_pvp(data: dict) -> str:
    """战绩文字（不看图也能读）。"""
    if data.get("error"):
        return f"查询 {data.get('target')} 战绩失败：{data['error']}"
    lines = [f"米米号 {data['target']} 巅峰战绩"]
    ts = time.strftime("%Y-%m-%d %H:%M", time.localtime(data.get("queriedAt") or time.time()))
    lines.append(f"获取时间 {ts}")
    for mode in ("竞技", "狂野", "专家", "大师"):
        b = (data.get("pvp") or {}).get(mode) or {}
        if not b.get("当前") and not b.get("总场"):
            continue
        cur = (b.get("当前") or {}).get("text", "-")
        top = (b.get("最高") or {}).get("text", "-")
        rate = (b.get("胜率") or {}).get("text", "-")
        lines.append(f"{mode}：{cur}｜历史 {top}｜{rate}")
    return "\n".join(lines)


# ══════════════════════════════════════════════════════════
# 工具 2：查阵容
# ══════════════════════════════════════════════════════════
def query_roster_sync(target: int, account: str | None = None,
                      password: str | None = None, *,
                      want_image: bool = True,
                      image_dir: str | None = None,
                      pool_of=None) -> dict:
    """只查 12 只阵容（含渲染图）。

    返回:
        {"target": 米米号, "queriedAt": ts,
         "roster": {"count", "attack": [...], "standby": [...], "pets": [...]},
         "image": 路径 or None, "error": None}
    """
    account, password = _creds(account, password)
    target = int(target)
    if not 0 < target <= 0xFFFFFFFF:
        raise ValueError("目标米米号必须是无符号 32 位")

    h = _import_headless()

    out: dict = {"target": target, "queriedAt": time.time(),
                 "roster": {}, "profile": {}, "image": None, "error": None}
    sock = None
    try:
        sock, ser, uid = h.login(account, password)
        reader = _Reader(sock)
        sock.sendall(h.pack(41635, uid, struct.pack(">I", target), ser))
        out["roster"] = _parse_roster(reader.response(41635, timeout=8.0))
        _attach_names(out["roster"])      # 文字回执要复述名字（2026-11-28 补）

        # 套装 / 独立部件 / 称号 —— 同一条连接顺手查完，不额外登录
        clothes: list[tuple[int, int]] = []
        cur_title = 0
        try:
            sock.sendall(h.pack(2051, uid, struct.pack(">I", target), ser))
            clothes = _parse_2051_clothes(reader.response(2051, timeout=8.0))
        except Exception as e:
            out.setdefault("warnings", []).append(f"2051 套装读取失败: {type(e).__name__}")
        try:
            sock.sendall(h.pack(2052, uid, struct.pack(">I", target), ser))
            cur_title = _parse_2052_last_int(
                reader.response(2052, timeout=8.0), CUR_TITLE_OFFSET)
        except Exception as e:
            out.setdefault("warnings", []).append(f"2052 称号读取失败: {type(e).__name__}")
        out["profile"] = _resolve_profile(clothes, cur_title)
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {e}"
    finally:
        if sock:
            try:
                sock.close()
            except Exception:
                pass

    if want_image and out["roster"].get("pets"):
        try:
            out["image"] = _render(target, out["roster"], image_dir, pool_of=pool_of)
        except Exception as e:
            out.setdefault("warnings", []).append(f"渲染失败: {e}")
    return out


# ══════════════════════════════════════════════════════════
# 套装 / 独立部件 / 称号（2051 + 2052）
# ══════════════════════════════════════════════════════════
def _parse_2051_clothes(data: bytes) -> list[tuple[int, int]]:
    """从 2051 UserInfo 里取装备列表，返回 [(部件ID, 等级)]。

    ★ **clothes 是 (部件ID, 等级) 交替**，不是一个 ID 数组再跟一个等级数组。
      按后者拆会读出 [1301035, 0, 1301036, 0, …] 这种夹零乱值，
      而且永远对不上 equip 表 —— 2026-11-20 之前就是这么错的。

    字段顺序（IronsBot packets/user.py 的 UserInfo.unpack）：
        user_id(4) nick(16) color(4) texture(4) vip(4) vip_flags(1)
        status/map_type/map_id/is_can_be_teacher/teacher_id/student_id/
        graduation_count/vip_level/team_id/team_is_show —— 10 个 u32
        clothes_count(4) → 然后 clothes_count 组 (部件ID, 等级)
    算下来 clothes 从 +77 开始，和实测包一致。
    """
    pos = 0

    def u32() -> int:
        nonlocal pos
        v = struct.unpack_from(">I", data, pos)[0]
        pos += 4
        return v

    if len(data) < 77:
        return []
    u32()               # user_id
    pos += 16           # nick
    u32()               # color
    u32()               # texture
    u32()               # vip
    pos += 1            # vip_flags (u8)
    for _ in range(10):  # status … team_is_show
        u32()
    n = u32()
    if not 0 <= n <= 40 or pos + n * 8 > len(data):
        return []
    return [(u32(), u32()) for _ in range(n)]


def _parse_2052_last_int(data: bytes, offset: int) -> int:
    """按固定偏移取一个 u32；越界返回 0。"""
    if len(data) < offset + 4:
        return 0
    return struct.unpack_from(">I", data, offset)[0]


def _resolve_profile(clothes: list[tuple[int, int]], cur_title: int) -> dict:
    """把部件 ID 归组成套装、把称号 ID 换成名字。全部走本地库。

    返回 shape::
        {"suit": {"id": 447, "name": "晨曦之星战甲", "parts": ["晨曦战盔", …]},
         "extras": ["漫游者-AH"],
         "title": {"id": 300, "name": "神话", "desc": "体力+100，防御+25，特防+25"}}
    任一项查不到就缺省为空，调用方按「没有就不显示」处理。
    """
    import sqlite3

    out: dict = {"suit": None, "extras": [], "title": None}
    try:
        con = sqlite3.connect("file:" + str(_seerapi_path()).replace("\\", "/") + "?mode=ro", uri=True)
    except Exception:
        return out
    try:
        by_suit: dict[int, list[str]] = {}
        for eid, _lv in clothes:
            row = con.execute("select name, suit_id from equip where id=?", (eid,)).fetchone()
            if not row:
                continue
            name, sid = row
            if sid:
                by_suit.setdefault(int(sid), []).append(name)
            else:
                out["extras"].append(name)
        if by_suit:
            # 部件最多的那个套装当作「身上这套」
            sid, parts = max(by_suit.items(), key=lambda kv: len(kv[1]))
            srow = con.execute("select name from suit where id=?", (sid,)).fetchone()
            suit_name = srow[0] if srow else f"套装{sid}"
            out["suit"] = {"id": sid, "name": suit_name, "parts": parts}
            # ★ 2026-11-20 修：原来只取「部件最多」的那套，**其余套装的部件直接丢掉**。
            #   混搭（比如 3 件晨曦 + 3 件别的）时会凭空少报，用户看到的和身上穿的
            #   对不上。这里把非主套装的部件也放进 extras，并标出它属于哪套。
            #   并列时 max() 取字典序第一个，这个是可接受的（两套件数相同，
            #   报哪套都只是「主套装」的选择问题，但部件不会再丢）。
            for other_sid, other_parts in by_suit.items():
                if other_sid == sid:
                    continue
                orow = con.execute("select name from suit where id=?", (other_sid,)).fetchone()
                oname = orow[0] if orow else f"套装{other_sid}"
                out["extras"].extend(f"{p}（{oname}）" for p in other_parts)
        if cur_title:
            trow = con.execute(
                "select name, ability_desc from title_part where id=?", (cur_title,)
            ).fetchone()
            if trow:
                out["title"] = {"id": cur_title, "name": trow[0], "desc": trow[1] or ""}
            else:
                out["title"] = {"id": cur_title, "name": f"称号{cur_title}", "desc": ""}
    except Exception:
        pass
    finally:
        try:
            con.close()
        except Exception:
            pass
    return out


def _lookup_factory(roster: dict):
    import sqlite3

    seer = sqlite3.connect("file:" + str(_seerapi_path()).replace("\\", "/") + "?mode=ro", uri=True)
    skin_by_pet = {}
    for p in roster.get("pets") or []:
        sid = int(p.get("skinId") or 0)
        if sid and sid < 100000:
            skin_by_pet[int(p["id"])] = sid

    def lookup(pid: int) -> dict:
        r = seer.execute("select name, resource_id from pet where id=?", (pid,)).fetchone()
        if not r:
            return {}
        out = {"name": r[0], "resource_id": r[1], "skin": None}
        sid = skin_by_pet.get(pid)
        if sid:
            sr = seer.execute(
                "select name, resource_id from pet_skin where id=?", (sid,)
            ).fetchone()
            if sr and sr[1]:
                out["skin"] = {"resource_id": sr[1], "name": sr[0]}
                # 皮肤头像缺失时的备选链（按优先级）：
                #  ① 同名皮肤在别的机体上做过头像
                #     （星光艾欧「星际领航员」1400840 缺，老机体 3437 的 1400812 有）
                #  ② 同名独立精灵
                #     （「阿娅」是精灵 3399、「艾丽娅」是精灵 3403，皮肤资源缺但精灵头像在）
                alts: list[int] = []
                try:
                    for row in seer.execute(
                        "select resource_id from pet_skin "
                        "where name=? and pet_id!=? and resource_id is not null "
                        "order by pet_id",
                        (sr[0], pid),
                    ):
                        if row[0] and int(row[0]) not in alts and int(row[0]) != sr[1]:
                            alts.append(int(row[0]))
                except Exception:
                    pass
                try:
                    ap = seer.execute(
                        "select resource_id from pet where name=?", (sr[0],)
                    ).fetchone()
                    if ap and ap[0] and int(ap[0]) not in alts and int(ap[0]) != sr[1]:
                        alts.append(int(ap[0]))
                except Exception:
                    pass
                if alts:
                    out["skin"]["alt_resource_ids"] = alts
        return out

    return lookup, seer


def _prune_cache(out_dir: str, keep: int = 60) -> None:
    """只留最近 keep 张阵容图。每张 1.5MB，不清理几个月就是几个 G。"""
    try:
        files = sorted(
            Path(out_dir).glob("roster_*.png"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for old in files[keep:]:
            try:
                old.unlink()
            except OSError:      # 正被发送占用，下一轮再删
                pass
    except Exception:            # noqa: BLE001
        pass


def _default_roster_dir() -> str:
    try:
        from .seer_paths import roster_cache_dir
        return roster_cache_dir()
    except Exception:
        return os.path.join(os.path.dirname(os.path.abspath(__file__)), "cache", "roster")


def _render(target: int, roster: dict, image_dir: str | None, pool_of=None) -> str:
    from .render_roster_card import render_roster_to_file

    lookup, seer = _lookup_factory(roster)
    try:
        payload = {"target": target, "queriedAt": time.time(), "pets": roster.get("pets") or []}
        out_dir = image_dir or _default_roster_dir()
        os.makedirs(out_dir, exist_ok=True)
        out = os.path.join(out_dir, f"roster_{target}_{int(time.time())}.png")
        asyncio.run(render_roster_to_file(payload, lookup=lookup, out_path=out,
                                          pool_of=pool_of))
        _prune_cache(out_dir)
        return out
    finally:
        seer.close()


async def _render_async(target: int, roster: dict, image_dir: str | None, pool_of=None) -> str:
    """Async roster render on the caller's event loop (no nested asyncio.run)."""
    from .render_roster_card import render_roster_to_file

    lookup, seer = _lookup_factory(roster)
    try:
        payload = {"target": target, "queriedAt": time.time(), "pets": roster.get("pets") or []}
        out_dir = image_dir or _default_roster_dir()
        os.makedirs(out_dir, exist_ok=True)
        out = os.path.join(out_dir, f"roster_{target}_{int(time.time())}.png")
        await render_roster_to_file(payload, lookup=lookup, out_path=out, pool_of=pool_of)
        _prune_cache(out_dir)
        return out
    finally:
        seer.close()


async def query_roster_async(target: int, account: str | None = None,
                             password: str | None = None, *,
                             want_image: bool = True,
                             image_dir: str | None = None,
                             pool_of=None) -> dict:
    data = await asyncio.to_thread(
        query_roster_sync, target, account, password,
        want_image=False, image_dir=image_dir, pool_of=pool_of,
    )
    if want_image and not data.get("error") and (data.get("roster") or {}).get("pets"):
        try:
            data["image"] = await _render_async(target, data["roster"], image_dir, pool_of=pool_of)
        except Exception as exc:  # noqa: BLE001
            data.setdefault("warnings", []).append(f"渲染失败: {exc}")
    return data


def format_roster(data: dict) -> str:
    """阵容文字（配图用的简短说明）。

    带上套装 / 独立部件 / 称号 —— 这三样才是「这个号现在什么状态」缺的部分。
    以及出战/待命的**精灵名清单 + 每只装了几颗刻印**（2026-11-28 补）。
    ★ 查不到的项**整行不出现**，不要写「未获取/未知」，否则模型会自己补话。
    ★ 刻印只数**个数**（`印2/3`）：41635 给的是刻印实例 ID，推不出是哪颗，
      别在文字里猜名字。
    """
    if data.get("error"):
        return f"查询 {data.get('target')} 阵容失败：{data['error']}"
    r = data.get("roster") or {}
    prof = data.get("profile") or {}
    ts = time.strftime("%Y-%m-%d %H:%M", time.localtime(data.get("queriedAt") or time.time()))

    lines = [f"米米号 {data['target']} 阵容", f"获取时间 {ts}"]

    suit = prof.get("suit")
    if suit:
        lines.append(f"套装：{suit['name']}（{'、'.join(suit['parts'])}）")
    extras = prof.get("extras") or []
    if extras:
        lines.append(f"独立部件：{'、'.join(extras)}")
    title = prof.get("title")
    if title:
        desc = f"　{title['desc']}" if title.get("desc") else ""
        lines.append(f"称号：{title['name']}{desc}")

    lines.append(f"共 {r.get('count', 0)} 只（出战 {len(r.get('attack') or [])} / "
                 f"待命 {len(r.get('standby') or [])}）")
    for pets, prefix in ((r.get("attack") or [], "出战"), (r.get("standby") or [], "待命")):
        if not pets:
            continue
        parts = [f"{p.get('name') or ('#' + str(p.get('id')))} 刻印{mintmark_count(p)}/3"
                 for p in pets]
        lines.append(f"{prefix}：{'、'.join(parts)}")
    return "\n".join(lines)


# ══════════════════════════════════════════════════════════
if __name__ == "__main__":
    if len(sys.argv) < 3:
        print("用法:\n  python -m astrbot_plugin_seer_expert.seer_pvp pvp 米米号\n"
              "  python -m astrbot_plugin_seer_expert.seer_pvp roster 米米号")
        sys.exit(1)
    act, tgt = sys.argv[1], int(sys.argv[2])
    if act == "pvp":
        print(format_pvp(query_pvp_sync(tgt)))
    elif act == "roster":
        d = query_roster_sync(tgt)
        print(format_roster(d))
        if d.get("image"):
            print(f"\n图: {d['image']}")
    else:
        print(f"未知动作 {act}")
