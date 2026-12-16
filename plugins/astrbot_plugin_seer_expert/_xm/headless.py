"""赛尔号无头客户端 —— 自己建 TCP 连接，不碰游戏进程

协议来源（已实测验证）：
  · oldml/saixiaoxi  backend/src/core/auth/login.py
  · oldml/saixiaoxi  backend/src/network/packet/send.py
  · oldml/saixiaoxi  backend/src/core/crypto/algorithms.py

★ 帧格式（关键，之前理解错过）：
  [4B length][1B version][4B cmd_id][4B user_id][4B result][body]
  · 登录包 version = 0x31
  · user_id = 自己的米米号（不是会话号）
  · result 是累积校验值，种子来自登录回包的 result

★ result 算法：
  crc8 = body 所有字节 XOR   (cmdId > 1000 时)
  result(n) = result(n-1) + crc8 + int(result(n-1)/-3)
              + len(body)%17 + cmdId%23 + 120

★ 登录：
  1. HTTP account-co.61.com/index.php 换 session（密码 md5 单次）
  2. TCP 连 175.24.235.221:1225
  3. 发 cmdId=1001，body = session(16B) + 492B 固定尾巴
  4. 回包 result=25/37/57/... 都算成功，body 前 4 字节是米米号
  5. 用回包的 result 作为后续累积种子

★ 已验证的查询：
  40002 USER_FOREVER_VALUE   任意米米号的巅峰战绩（16 字段）
  41298 GET_IDCARD_USERINFO  模式1=基础信息 模式5=主页展示4只

用法：
  python headless.py login
  python headless.py pvp <目标米米号>
  python headless.py lineup <目标米米号>

服务账号与密码只从环境变量读（SEER_ACCOUNT / SEER_PASSWORD），
**代码里不留任何真实米米号** —— 它只是查询目标，用谁看你自己的号填谁。
"""
from __future__ import annotations

import hashlib
import json
import os
import socket
import struct
import sys
import time
from pathlib import Path

GAME_HOST = "175.24.235.221"
GAME_PORT = 1225
AUTH_URL = "https://account-co.61.com/index.php"
DEBUG = os.environ.get("SEER_HEADLESS_DEBUG", "").strip() in ("1", "true", "yes", "on")


def _log(msg: str) -> None:
    """诊断输出。默认静音 —— 每次查询都打 4 行会把 bot 日志灌满（2026-11-21 改）。"""
    if DEBUG:
        print(msg)

TAIL_PATH = Path(os.environ.get("TEMP", "/tmp")) / "login_tail.txt"
LOCAL_TAIL_PATH = Path(__file__).resolve().parent / "login_tail.txt"


def _load_login_tail() -> str:
    """优先读同目录 login_tail.txt，其次回退 Temp，避免系统清 Temp 后哑火。"""
    for p in (LOCAL_TAIL_PATH, Path(TAIL_PATH)):
        if p.is_file():
            return p.read_text(encoding="utf-8").strip()
    raise FileNotFoundError(
        f"找不到 login_tail.txt（已查：{LOCAL_TAIL_PATH} 与 {TAIL_PATH}）"
    )

# 段位编号 → 名字（玩家 2026-11-06 确认的完整顺序）
RANK_NAMES = {0: "学徒", 1: "猛将", 2: "天骄", 3: "王者", 4: "圣皇"}


def rank_display(rk: int, star: int) -> str:
    """段位显示。圣皇满 100 星后叫「宇宙圣皇」，纯装饰，数值不变。"""
    name = RANK_NAMES.get(rk, f"段位{rk}")
    if rk == 4 and star >= 100:
        name = "宇宙圣皇"
    return f"{name} {star}星"

FIELDS = {
    124801: ("竞技", "当前"), 124802: ("竞技", "最高"),
    124804: ("竞技", "胜场"), 124805: ("竞技", "总场"),
    124791: ("狂野", "当前"), 124792: ("狂野", "最高"),
    124793: ("狂野", "胜场"), 124794: ("狂野", "总场"),
    129441: ("专家", "当前"), 129443: ("专家", "最高"),
    129446: ("专家", "胜场"), 129447: ("专家", "总场"),
    408302: ("大师", "当前"), 408303: ("大师", "最高"),
    408306: ("大师", "胜场"), 408307: ("大师", "总场"),
}
PACKED_MODES = {"竞技", "狂野", "大师"}      # 段位/星数打包；专家直接是分数


# ══════════════════════════════════════════════════════════
class Serial:
    """result 累积校验"""

    def __init__(self, seed: int = 0) -> None:
        self.result = seed

    def next(self, cmd_id: int, body: bytes) -> int:
        crc8 = 0
        if cmd_id > 1000:
            for b in body:
                crc8 ^= b
        a = self.result
        self.result = a + crc8 + int(a / -3) + (len(body) % 17) + (cmd_id % 23) + 120
        return self.result


def pack(cmd_id: int, user_id: int, body: bytes, ser: Serial, version: int = 0x31) -> bytes:
    result = ser.next(cmd_id, body)
    head = (
        struct.pack(">B", version)
        + struct.pack(">I", cmd_id)
        + struct.pack(">I", user_id)
        + struct.pack(">I", result)
    )
    total = 4 + len(head) + len(body)
    return struct.pack(">I", total) + head + body


def recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("连接已断开")
        buf += chunk
    return buf


def recv_one(sock: socket.socket):
    try:
        length = struct.unpack(">I", recv_exact(sock, 4))[0]
        if length < 17 or length > 2_000_000:
            return None
        rest = recv_exact(sock, length - 4)
    except (ConnectionError, socket.timeout):
        return None
    version = rest[0]
    cmd_id = struct.unpack(">I", rest[1:5])[0]
    user_id = struct.unpack(">I", rest[5:9])[0]
    result = struct.unpack(">I", rest[9:13])[0]
    return cmd_id, result, rest[13:]


# ══════════════════════════════════════════════════════════
def fetch_session(account: str, password: str) -> bytes:
    import urllib.parse
    import urllib.request

    pwd_md5 = hashlib.md5(password.encode()).hexdigest()
    ts = str(int(time.time() * 1000))
    cb = f"jQuery19008830978978300397_{ts}"
    params = {
        "r": "userIdentity/authenticate", "callback": cb, "account": account,
        "rememberAcc": "false", "passwd": pwd_md5, "rememberPwd": "true",
        "vericode": "", "game": "02", "tad": "none", "_": ts,
    }
    url = AUTH_URL + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    text = urllib.request.urlopen(req, timeout=15).read().decode("utf-8", "ignore").strip()
    i, j = text.find("("), text.rfind(")")
    payload = json.loads(text[i + 1:j])
    if payload.get("result") != 0:
        raise RuntimeError(f"登录失败: {payload.get('err_desc') or payload}")
    sess = (payload.get("data") or {}).get("session")
    if not sess:
        raise RuntimeError("响应里没有 session")
    return bytes.fromhex(sess)


def login(account: str, password: str, timeout: float = 15.0):
    uid = int(account)
    session = fetch_session(account, password)
    _log(f"[1] session 拿到（{len(session)} 字节）")

    sock = socket.create_connection((GAME_HOST, GAME_PORT), timeout=timeout)
    sock.settimeout(timeout)
    _log(f"[2] 已连 {GAME_HOST}:{GAME_PORT}")

    tail = _load_login_tail()
    body = session + bytes.fromhex(tail)
    sock.sendall(pack(1001, uid, body, Serial(), version=0x31))
    _log(f"[3] 发 LOGIN_IN  {len(pack(1001, uid, body, Serial(), 0x31))}B（重算麻烦，仅显示）")

    login_reply = None
    for _ in range(40):
        got = recv_one(sock)
        if not got:
            break
        cmd, result, rbody = got
        if DEBUG:
            print(f"    收到 cmd={cmd} result={result} body={len(rbody)}B")
        if cmd == 1001:
            login_reply = (cmd, result, rbody)
            break
    if not login_reply:
        raise RuntimeError("登录没拿到 1001 回包")
    _cmd, seed, rbody = login_reply
    if len(rbody) < 4:
        raise RuntimeError("登录回包 body 太短")
    echoed = struct.unpack(">I", rbody[0:4])[0]
    if echoed != uid:
        raise RuntimeError(f"回包米米号不对: {echoed} != {uid}")
    # ★ result 种子来自登录回包（saixiaoxi receive.py:67-68）
    _log(f"[4] 登录成功  result种子={seed}  回包{len(rbody)}B  米米号={echoed}")
    return sock, Serial(seed), uid


def query(sock, ser, uid, cmd_id, body: bytes, wait: float = 1.5, drains: int = 40, version: int = 0x31):
    sock.sendall(pack(cmd_id, uid, body, ser, version))
    out = []
    sock.settimeout(wait)
    for _ in range(drains):
        got = recv_one(sock)
        if not got:
            break
        out.append(got)
        if got[0] == cmd_id:
            break
    return out


def u32s(b: bytes):
    return [struct.unpack(">I", b[j:j + 4])[0] for j in range(0, len(b) - len(b) % 4, 4)]


# ══════════════════════════════════════════════════════════
def cmd_login(account, password):
    sock, ser, uid = login(account, password)
    print("[✓] 登录可用")
    # 心跳自检
    r = query(sock, ser, uid, 1002, struct.pack(">I", 512), wait=2.0)
    print(f"    心跳 1002: {[(c, len(b)) for c, _, b in r]}")
    sock.close()


def cmd_pvp(account, password, target: int):
    sock, ser, uid = login(account, password)
    print(f"[✓] 开始查 {target}\n")
    res = {}
    for fid in FIELDS:
        body = struct.pack(">I", target) + struct.pack(">I", fid)
        got = query(sock, ser, uid, 40002, body, wait=1.2)
        hit = [g for g in got if g[0] == 40002]
        if not hit:
            print(f"  {FIELDS[fid][0]}·{FIELDS[fid][1]:4s}  ✗ 无回包")
            continue
        b = hit[0][2]
        if DEBUG:
            print(f"    [DEBUG] fid={fid} {len(b)}B {b.hex()}")
        u = u32s(b)
        val = u[0] if u else None
        res[fid] = val
        mode, kind = FIELDS[fid]
        if val is None:
            print(f"  {mode}·{kind:4s}  ✗ 空 body")
        elif kind in ("当前", "最高") and mode in PACKED_MODES:
            rk, star = val & 0xFFFF, (val >> 16) & 0xFFFF
            print(f"  {mode}·{kind:4s} = {val:>10}  → {rank_display(rk, star)}")
        else:
            print(f"  {mode}·{kind:4s} = {val}")

    # 胜率汇总
    print()
    modes = {}
    for fid, val in res.items():
        mode, kind = FIELDS[fid]
        modes.setdefault(mode, {})[kind] = val
    for m in ("竞技", "狂野", "专家", "大师"):
        d = modes.get(m, {})
        win, total = d.get("胜场"), d.get("总场")
        if win is None or total is None:
            continue
        if total == 0:
            print(f"  {m:4s} 胜率 = 当前赛季未参赛")
        else:
            print(f"  {m:4s} 胜率 = {win}/{total} = {win / total * 100:.2f}%")
    sock.close()


def cmd_lineup(account, password, target: int):
    sock, ser, uid = login(account, password)
    print(f"[✓] 探测 {target} 的阵容协议\n")

    print("── 41298 GET_IDCARD_USERINFO 全模式扫描 ──")
    for mode in range(1, 9):
        body = struct.pack(">I", mode) + struct.pack(">I", target) + struct.pack(">II", 0, 0)
        got = query(sock, ser, uid, 41298, body, wait=1.2)
        hit = [g for g in got if g[0] == 41298]
        if not hit:
            print(f"  模式{mode}  → 无回包")
            continue
        b = hit[0][2]
        if not b:
            print(f"  模式{mode}  → 空包")
            continue
        u = u32s(b)
        print(f"  模式{mode}  → {len(b):>5}B  u32前10={u[:10]}")
        pets = [u[k] for k in range(1, len(u) - 3)
                if 1000 <= u[k] <= 5400 and u[k + 1] == 0 and u[k + 2] == 0 and u[k + 3] == 0]
        if pets:
            print(f"      ★ 疑似精灵 {len(pets)} 只: {pets}")

    print("\n── 41298 模式5 分页探测（第3/4参数从0改成1..3）──")
    for p3 in (0, 1, 2, 3):
        for p4 in (0, 1, 2, 3):
            if p3 == 0 and p4 == 0:
                continue
            body = struct.pack(">I", 5) + struct.pack(">I", target) + struct.pack(">II", p3, p4)
            got = query(sock, ser, uid, 41298, body, wait=1.0)
            hit = [g for g in got if g[0] == 41298]
            if hit and hit[0][2]:
                b = hit[0][2]
                u = u32s(b)
                pets = [u[k] for k in range(1, len(u) - 3)
                        if 1000 <= u[k] <= 5400 and u[k + 1] == 0 and u[k + 2] == 0 and u[k + 3] == 0]
                print(f"  [5,target,{p3},{p4}] → {len(b):>5}B  精灵{pets}")
            else:
                print(f"  [5,target,{p3},{p4}] → 空/无回包")

    print("\n── 43706 GET_PET_INFO_BY_ONCE 带目标 ID ──")
    for desc, body in (
        ("[target]", struct.pack(">I", target)),
        ("[0,target]", struct.pack(">II", 0, target)),
        ("[target,0]", struct.pack(">II", target, 0)),
        ("[1,target]", struct.pack(">II", 1, target)),
    ):
        got = query(sock, ser, uid, 43706, body, wait=2.0)
        hit = [g for g in got if g[0] == 43706]
        if hit and hit[0][2]:
            b = hit[0][2]
            u = u32s(b)
            print(f"  {desc:14s} → {len(b):>5}B  u32前6={u[:6]}")
            pets = [u[k] for k in range(1, len(u) - 3)
                    if 1 <= u[k] <= 5400 and u[k + 1] == 0 and u[k + 2] == 0 and u[k + 3] == 0]
            if pets:
                print(f"      ★ 精灵 {len(pets)} 只: {pets[:20]}")
        else:
            print(f"  {desc:14s} → 无回包/空")

    print("\n── 2361 GET_LOVE_PET_LIST 带目标 ID ──")
    for desc, body in (
        ("[target]", struct.pack(">I", target)),
        ("[0,target]", struct.pack(">II", 0, target)),
        ("[1,target]", struct.pack(">II", 1, target)),
    ):
        got = query(sock, ser, uid, 2361, body, wait=2.0)
        hit = [g for g in got if g[0] == 2361]
        if hit and hit[0][2]:
            b = hit[0][2]
            u = u32s(b)
            print(f"  {desc:14s} → {len(b):>5}B  u32前6={u[:6]}")
        else:
            print(f"  {desc:14s} → 无回包/空")

    print("\n── 41921 / 41922 阵容配置（之前抓到是 12 套配置）──")
    for cmd, desc, mk in (
        (41921, "[target]", lambda t: struct.pack(">I", t)),
        (41921, "[0,target]", lambda t: struct.pack(">II", 0, t)),
        (41922, "[2,target]", lambda t: struct.pack(">II", 2, t)),
        (41922, "[target,2]", lambda t: struct.pack(">II", t, 2)),
    ):
        body = mk(target)
        got = query(sock, ser, uid, cmd, body, wait=1.5)
        hit = [g for g in got if g[0] == cmd]
        if hit and hit[0][2]:
            b = hit[0][2]
            u = u32s(b)
            print(f"  {cmd} {desc:12s} → {len(b):>5}B  u32前12={u[:12]}")
            pets = [u[k] for k in range(len(u)) if 1 <= u[k] <= 5400]
            if pets:
                print(f"      候选精灵ID: {pets[:20]}")
        else:
            print(f"  {cmd} {desc:12s} → 无回包/空")

    print("\n── 2303 GET_PET_LIST ——")
    for desc, body in (("[target]", struct.pack(">I", target)),
                       ("[0,target]", struct.pack(">II", 0, target)),
                       ("[target,0]", struct.pack(">II", target, 0))):
        got = query(sock, ser, uid, 2303, body, wait=1.5)
        hit = [g for g in got if g[0] == 2303]
        print(f"  {desc:14s} → {'%dB' % len(hit[0][2]) if hit else '无回包'}")

    print("\n── 2051 / 2052 ——")
    for cmd, nm in ((2051, "GET_SIM_USERINFO"), (2052, "GET_MORE_USERINFO")):
        body = struct.pack(">I", target)
        got = query(sock, ser, uid, cmd, body, wait=2.0)
        hit = [g for g in got if g[0] == cmd]
        if hit:
            b = hit[0][2]
            cn = "".join(c for c in b.decode("utf-8", "ignore") if "\u4e00" <= c <= "\u9fff")
            print(f"  {cmd} {nm:20s} → {len(b)}B 「{cn[:20]}」")
        else:
            print(f"  {cmd} {nm:20s} → 无回包")

    sock.close()


# ── 巅峰限制池投票（2026-11-14 加）────────────────────────────────
# 协议来源：Murmansk5000/IronsBot 的 headless_seer
#   cmd 4481 GET_DAILY_RANK_INFO
#   body = DailyRankParam(key, sub_key, start, end)  → 4 个 u32 大端
#   key=191 限制池（限2）取前 20；key=192 准限制池（限3）取前 30
#   响应 = DailyRankList：u32 count + count × (u32 id + i32 score + 16B nick[utf8定长])
#
# 这条接口就是「投票数据」的真正来源 —— 游戏里那个榜本来就是玩家投出来的。
VOTE_KEYS = {191: ("限制池（限2）", 19), 192: ("准限制池（限3）", 29)}


_NAME_CACHE: dict[int, str] = {}


def _pet_names() -> dict[int, str]:
    """精灵 id → 名字。查 seerapi.pet，回落手册 pets.db。

    2026-11-14 实测：4481 返回的 16 字节「nick」服务端**根本不填**（全零），
    说明这个榜的榜项是**精灵**不是玩家 —— 那个字段应该叫「附加名」之类的占位。
    真正要显示的是把 id 换成精灵名。
    """
    global _NAME_CACHE
    if _NAME_CACHE:
        return _NAME_CACHE
    import sqlite3
    from pathlib import Path
    here = Path(__file__).resolve()
    # .../core/data/plugins/astrbot_plugin_seer_expert/_xm/headless.py
    #   parents[0]=_xm  [1]=插件目录  [2]=plugins  [3]=data ← 这层
    data_dir = here.parents[3] / "plugin_data"
    for db, sql in (
        (data_dir / "astrbot_plugin_seer_info" / "seerapi.sqlite",
         "select id, name from pet"),
        (data_dir / "astrbot_plugin_seer_expert" / "manual_db" / "pets.db",
         "select ID, Name from pets"),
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


def _parse_rank_list(body: bytes) -> list[dict]:
    """解 DailyRankList → [{id, name, score, nick}]。"""
    if len(body) < 4:
        return []
    count = struct.unpack(">I", body[:4])[0]
    names = _pet_names()
    off = 4
    out = []
    for _ in range(min(count, 200)):        # 防御：count 异常大时截断
        if off + 24 > len(body):
            break
        pid = struct.unpack(">I", body[off:off + 4])[0]
        score = struct.unpack(">i", body[off + 4:off + 8])[0]
        raw_nick = body[off + 8:off + 24]
        nick = raw_nick.split(b"\x00", 1)[0].decode("utf-8", "ignore")
        out.append({
            "id": pid,
            "name": names.get(pid, ""),
            "score": score,
            "nick": nick,
        })
        off += 24
    return out


def cmd_vote(account, password, sub_key: int = 0, key: int = 191):
    """查巅峰限制池投票榜。

    key=191 限制池（限2），key=192 准限制池（限3）。
    sub_key 是期次（例如 20261106），传 0 看服务端默认给哪一期。
    """
    label, end = VOTE_KEYS.get(key, ("未知池", 19))
    sock, ser, uid = login(account, password)
    print(f"[✓] 查 {label} 投票榜  key={key} sub_key={sub_key} start=0 end={end}\n")

    body = struct.pack(">IIII", key, sub_key, 0, end)
    got = query(sock, ser, uid, 4481, body, wait=2.5)
    hit = [g for g in got if g[0] == 4481]
    if not hit:
        print("  ✗ 无回包（可能上线受限 / 账号没进过这个榜 / sub_key 不对）")
        return
    _cmd, result, rbody = hit[0]
    print(f"  收到 {len(rbody)}B  result={result}")
    if DEBUG:
        print(f"  [DEBUG] {rbody[:120].hex()}")
    rows = _parse_rank_list(rbody)
    if not rows:
        print("  ✗ 解析出 0 条")
        return
    # JSON 模式：给插件/脚本调用（python headless.py vote 191 20261030 --json）
    if "--json" in sys.argv:
        import json as _json
        print(_json.dumps({
            "key": key, "label": label, "sub_key": sub_key,
            "count": len(rows), "rows": rows,
        }, ensure_ascii=False))
        return

    print(f"\n  {label} 投票榜 {len(rows)} 条：")
    for i, r in enumerate(rows, 1):
        nm = r["name"] or r["nick"] or f"#{r['id']}"
        extra = f"  (id {r['id']})" if r["name"] else ""
        print(f"    {i:>2}. {nm:<18} {r['score']:>5} 票{extra}")


def main():
    global DEBUG
    if len(sys.argv) < 2:
        print(__doc__)
        return 1
    # 服务账号：从环境变量读，别把号写进代码
    #   Windows: set SEER_ACCOUNT=你的米米号 & set SEER_PASSWORD=密码
    #   Linux:   export SEER_ACCOUNT=... SEER_PASSWORD=...
    account = os.environ.get("SEER_ACCOUNT", "")
    password = os.environ.get("SEER_PASSWORD", "")
    if not account or not password:
        print("缺服务账号：请先设 SEER_ACCOUNT / SEER_PASSWORD 环境变量")
        print("（查战绩/阵容需要一个专用的赛尔号小号，同一账号只能一个在线）")
        return 1
    action = sys.argv[1]

    if action == "login":
        cmd_login(account, password)
    elif action == "pvp":
        # ★ 2026-11-23：原来不传参就默认查作者自己的号 —— 那是真实账号，不该留在代码里。
        #   改成必填：目标米米号跟「用哪个号登录」是两件事，别让它俩耦合。
        if len(sys.argv) < 3:
            print("缺目标米米号：python headless.py pvp <米米号>")
            return 1
        cmd_pvp(account, password, int(sys.argv[2]))
    elif action == "vote":
        # python headless.py vote [191|192] [sub_key]
        _k = int(sys.argv[2]) if len(sys.argv) > 2 else 191
        _sk = int(sys.argv[3]) if len(sys.argv) > 3 else 0
        cmd_vote(account, password, _sk, _k)
    elif action == "lineup":
        if len(sys.argv) < 3:
            print("缺目标米米号：python headless.py lineup <米米号>")
            return 1
        cmd_lineup(account, password, int(sys.argv[2]))
    else:
        print(f"未知动作: {action}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
