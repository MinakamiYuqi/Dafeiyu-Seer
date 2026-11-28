# -*- coding: utf-8 -*-
"""兑换码代换 —— 私聊绑定、群里本人触发、登录他自己的号去换。

## 流程（鱼片 2026-11-22 定）

```
私聊 /绑定 米米号 密码      → 一个 QQ 可以绑多个号，第一个自动成为默认
群里 /兑换 码               → 默认用默认号；只有绑定本人的 sender_id 能触发
群里 /兑换 码 945266209     → 指定用哪个号（鱼片：必须他明确说了才换号）
执行前先查在线（2157）      → 在线就回「先退游戏」，否则等于把他自己挤下线
登录他的号 → 43267 → 群里直接报物品
失败直说，不重试、不记幂等
```

## 三条设计口径（都是鱼片定的，别改）

1. **结果群里直接发** —— 重要的码不会往群里丢，群里走的都是限量全民码，公开没坏处。
2. **不做幂等表** —— 码是一次性的，失败就直说「换不出来」，重试纯浪费。
3. **不做限流** —— 监控号每天重登几百次都没事，实证过。

## 密码存哪

密文进 `<data_dir>/redeem.db`，**密钥单独放 `~/.dsh/.redeem_key`**。
分开是为了：备份/同步 plugin_data 时不会把密钥一起带走，光拿到库解不开。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import time
from pathlib import Path

logger = logging.getLogger("seer_redeem")

#: 兑换记录文件（相对 plugin_data）；滚动保留最近 TRACE_KEEP 条
TRACE_FILE = "redeem_trace.jsonl"
TRACE_KEEP = 50


def append_trace(data_dir, *, mmid, code: str, result: dict, reply: str) -> None:
    """把一次兑换的**完整结果**追加进 `redeem_trace.jsonl`（滚动保留最近 50 条）。

    ★ 2026-11-28 鱼片提的：皮肤那次「换了，但事后没地方查」——
      当时 `_xm.redeem` 一个字段都不记，`traces.db` 也没有工具 span，
      `redeem.db` 只存绑定，最后只能靠"上号看到皮肤"倒推。
      所以这里**原始 u32 数组也要存**（`raw`）—— 它才是事后唯一能复盘的证据。

    Args:
        data_dir: 插件的 plugin_data 目录。
        mmid: 用的米米号。
        code: 兑换码（已消耗，留着是为了对上"是哪一次"）。
        result: `_xm.redeem()` 的原始返回。
        reply: 发给用户的那段话（含解析结果，省得以后再翻代码重算）。
    """
    rec = {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "mmid": str(mmid),
        "code": code,
        "ok": bool(result.get("ok")),
        "tip": result.get("tip"),
        "codes": list(result.get("codes") or []),
        "raw": list(result.get("items") or []),
        "item_ids": [[int(a), int(b)] for a, b in (result.get("item_ids") or [])],
        "note": result.get("note") or "",
        "reply": reply,
    }
    p = Path(data_dir) / TRACE_FILE
    lines: list[str] = []
    if p.is_file():
        try:
            lines = p.read_text(encoding="utf-8").splitlines()
        except Exception:      # noqa: BLE001
            lines = []
    lines.append(json.dumps(rec, ensure_ascii=False))
    if len(lines) > TRACE_KEEP:
        lines = lines[-TRACE_KEEP:]
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")


def recent_traces(data_dir, mmid=None, mmids=None, limit: int = 5) -> list[dict]:
    """读最近的兑换记录（新的在前）。

    Args:
        mmid: 只看这一个号。
        mmids: 只看这几个号（一个人绑了多个号时用；和 mmid 同时给则两者都要满足）。
    """
    p = Path(data_dir) / TRACE_FILE
    if not p.is_file():
        return []
    want = {str(x) for x in mmids} if mmids is not None else None
    out: list[dict] = []
    try:
        for ln in p.read_text(encoding="utf-8").splitlines():
            ln = ln.strip()
            if not ln:
                continue
            try:
                rec = json.loads(ln)
            except Exception:      # noqa: BLE001
                continue
            _m = str(rec.get("mmid"))
            if mmid is not None and _m != str(mmid):
                continue
            if want is not None and _m not in want:
                continue
            out.append(rec)
    except Exception:      # noqa: BLE001
        return []
    return list(reversed(out))[: int(limit)]


#: 一个 QQ 可以绑多个米米号；`is_default=1` 的那个是 `/兑换` 不指定时用的
_SCHEMA = """
create table if not exists bind(
  qq text not null,
  mmid integer not null,
  pwd_enc blob not null,
  ts integer not null,
  is_default integer not null default 0,
  primary key(qq, mmid));
"""


def _key_path() -> Path:
    """密钥位置：用户目录下，和 plugin_data 分开放。"""
    return Path.home() / ".dsh" / ".redeem_key"


def _fernet():
    """取 Fernet 实例；没有密钥就生成一个（0600）。"""
    from cryptography.fernet import Fernet

    p = _key_path()
    if p.is_file():
        return Fernet(p.read_bytes().strip())
    p.parent.mkdir(parents=True, exist_ok=True)
    k = Fernet.generate_key()
    p.write_bytes(k)
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass          # Windows 上不生效，无害
    return Fernet(k)


def _con(data_dir: str | Path) -> sqlite3.Connection:
    db = Path(data_dir) / "redeem.db"
    con = sqlite3.connect(str(db), timeout=10)
    con.executescript(_SCHEMA)
    return con


def bind(data_dir, qq: str, mmid: int, pwd: str, make_default: bool = False) -> bool:
    """绑定一个米米号，返回它是否成了默认号。

    规则：**这个 QQ 的第一个号自动成为默认**；之后绑的不动默认，
    除非调用方显式传 `make_default=True`。

    Args:
        data_dir: plugin_data 目录。
        qq: 发指令那个人的 QQ 号。
        mmid: 要绑的米米号。
        pwd: 明文密码（只在这里出现一次，落盘前就加密）。
        make_default: 是否把这个号设为默认。
    """
    enc = _fernet().encrypt(str(pwd).encode("utf-8"))
    con = _con(data_dir)
    try:
        had = con.execute("select count(*) from bind where qq=?", (str(qq),)).fetchone()[0]
        con.execute(
            "insert or replace into bind(qq, mmid, pwd_enc, ts, is_default)"
            " values(?,?,?,?,"
            "   coalesce((select is_default from bind where qq=? and mmid=?), 0))",
            (str(qq), int(mmid), enc, int(time.time()), str(qq), int(mmid)))
        first = (had == 0)
        if first or make_default:
            con.execute("update bind set is_default=0 where qq=?", (str(qq),))
            con.execute("update bind set is_default=1 where qq=? and mmid=?",
                        (str(qq), int(mmid)))
        con.commit()
        return bool(first or make_default)
    finally:
        con.close()


def unbind(data_dir, qq: str, mmid: int | None = None) -> int:
    """解绑；`mmid=None` 表示全删。返回删掉几条。

    全删之后再绑，第一个又会自动成为默认。
    """
    con = _con(data_dir)
    try:
        if mmid is None:
            n = con.execute("delete from bind where qq=?", (str(qq),)).rowcount
        else:
            n = con.execute("delete from bind where qq=? and mmid=?",
                            (str(qq), int(mmid))).rowcount
        # 默认号被删了就把最早绑的那个提上来
        if n and con.execute("select count(*) from bind where qq=? and is_default=1",
                             (str(qq),)).fetchone()[0] == 0:
            row = con.execute("select mmid from bind where qq=? order by ts limit 1",
                              (str(qq),)).fetchone()
            if row:
                con.execute("update bind set is_default=1 where qq=? and mmid=?",
                            (str(qq), row[0]))
        con.commit()
        return n
    finally:
        con.close()


def list_binds(data_dir, qq: str) -> list[tuple[int, bool]]:
    """这个 QQ 绑了哪些号 —— `[(米米号, 是否默认), ...]`，按下标顺序稳定。"""
    con = _con(data_dir)
    try:
        rows = con.execute(
            "select mmid, is_default from bind where qq=? order by is_default desc, ts",
            (str(qq),)).fetchall()
    finally:
        con.close()
    return [(int(a), bool(b)) for a, b in rows]


def get_bind(data_dir, qq: str, mmid: int | None = None) -> tuple[int, str] | None:
    """取 `(米米号, 明文密码)`。

    `mmid=None` 时用默认号；显式给了就必须正好绑过那个号（不会退而求其次）。

    Args:
        data_dir: plugin_data 目录。
        qq: QQ 号。
        mmid: 指定米米号；None = 默认号。
    """
    con = _con(data_dir)
    try:
        if mmid is None:
            row = con.execute(
                "select mmid, pwd_enc from bind where qq=? and is_default=1",
                (str(qq),)).fetchone()
            if not row:
                row = con.execute(
                    "select mmid, pwd_enc from bind where qq=? order by ts limit 1",
                    (str(qq),)).fetchone()
        else:
            row = con.execute(
                "select mmid, pwd_enc from bind where qq=? and mmid=?",
                (str(qq), int(mmid))).fetchone()
    finally:
        con.close()
    if not row:
        return None
    try:
        pwd = _fernet().decrypt(row[1]).decode("utf-8")
    except Exception:      # noqa: BLE001  密钥换了/密文坏了
        return None
    return int(row[0]), pwd


def describe_binds(data_dir, qq: str) -> str:
    """给用户看自己绑了哪些号 —— 只报米米号，绝不回显密码。"""
    rows = list_binds(data_dir, qq)
    if not rows:
        return "还没绑定。私聊我发：/绑定 米米号 密码（可以绑多个，第一个是默认）"
    lines = []
    for mmid, is_def in rows:
        lines.append(f"· {mmid}" + ("（默认）" if is_def else ""))
    return "你绑定的米米号：\n" + "\n".join(lines) + "\n要换绑定的号：/默认 米米号"


def set_default(data_dir, qq: str, mmid: int) -> bool:
    """把某个已绑的号设为默认；没绑过返回 False。"""
    con = _con(data_dir)
    try:
        if con.execute("select count(*) from bind where qq=? and mmid=?",
                       (str(qq), int(mmid))).fetchone()[0] == 0:
            return False
        con.execute("update bind set is_default=0 where qq=?", (str(qq),))
        con.execute("update bind set is_default=1 where qq=? and mmid=?", (str(qq), int(mmid)))
        con.commit()
        return True
    finally:
        con.close()


_XM_MOD: dict = {"mtime": 0.0, "mod": None}


def _xm_redeem():
    """拿到 `_xm/redeem.py` 这个协议模块 —— **按文件 mtime 缓存**。

    ★ 2026-11-28 改（鱼片问「光重载插件不行吗」时挖出来的）：
      原来优先 `importlib.import_module("redeem")`，模块名是**裸名** `redeem`，
      而 AstrBot 重载插件时是按 `data.plugins.<插件>.*` 前缀清 sys.modules 的
      —— `"redeem"` 不带这个前缀，**清不到**。
      结果是：改了 `_xm/redeem.py` → 重载插件 → 拿到的还是旧模块，
      必须整进程重启才生效。今天给皮肤/精灵加的 `resolve_names` 兜底正好在这个文件里，
      所以这个坑很致命（改完不重启 → 皮肤还是显示"未知物品"）。

      现在改成按 `st_mtime` 判断：文件一变就重新 exec。
      重载插件后自然生效，甚至不改插件、下次调用也能跟上。

    ★ 为什么不再走 `import_module("redeem")`：
      那条路只在 `seer_pvp` 把 `_xm/` 注入过 sys.path 后才成立，而且必然吃到
      sys.modules 的旧缓存。现在改成"定位文件 → 按 mtime 缓存"，两条路合一。

    ★ 仍然保留 `SEER_XM_DIR` 覆盖语义（`seer_pvp._find_xm()` 定位到哪份就用哪份）。
    """
    import importlib.util
    import sys

    # ① 定位模块文件：优先 seer_pvp 找到的那份（可能是 SEER_XM_DIR 指定的），否则用插件自带的
    target: Path | None = None
    try:
        from .seer_pvp import _XM      # noqa: PLC0415
        if _XM:
            cand = Path(_XM) / "redeem.py"
            if cand.is_file():
                target = cand
    except Exception:      # noqa: BLE001
        pass
    if target is None:
        target = Path(__file__).resolve().parent / "_xm" / "redeem.py"

    # ② redeem.py 内部 `import headless` —— 保证它所在的目录在 sys.path 上
    if str(target.parent) not in sys.path:
        sys.path.insert(0, str(target.parent))

    # ③ 按 mtime 缓存
    try:
        mt = target.stat().st_mtime
    except OSError as exc:
        raise ImportError(f"找不到协议模块：{target}（{exc}）") from exc
    if _XM_MOD["mod"] is not None and _XM_MOD["mtime"] == mt:
        return _XM_MOD["mod"]

    spec = importlib.util.spec_from_file_location("_seer_redeem_proto", target)
    if spec is None or spec.loader is None:
        raise ImportError(f"找不到协议模块：{target}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _XM_MOD["mtime"], _XM_MOD["mod"] = mt, mod
    return mod
    """拿到 `_xm/redeem.py` 这个模块。

    ★ 不能直接 `from ._xm import redeem` —— `_xm` 目录**没有 `__init__.py`**，
      不是正规包。两条路：
        ① 插件正常运行时：`seer_pvp` 已经把 `_xm/` 注入 `sys.path`，`import redeem` 就行
        ② 拿不到（独立加载 / 包上下文缺失）：**按文件路径直接 exec**，不依赖任何 path
      2026-11-22 只写了 ① 的写法，结果 bot 回话里物品名全是「未知物品（id=…）」。
    """
    import importlib
    import importlib.util
    import sys

    try:
        from .seer_pvp import _XM      # noqa: PLC0415

        if _XM and str(_XM) not in sys.path:
            sys.path.insert(0, str(_XM))
        return importlib.import_module("redeem")
    except Exception:      # noqa: BLE001
        pass
    here = Path(__file__).resolve().parent / "_xm" / "redeem.py"
    spec = importlib.util.spec_from_file_location("_seer_redeem_proto", here)
    if spec is None or spec.loader is None:
        raise ImportError(f"找不到协议模块：{here}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _seerapi_db(data_dir=None):
    """定位 seerapi 库（物品名要从这里查）。

    ★ 别用 `Path(__file__).parents[N]` 推 —— 在实例里 `__file__` 在
      `core/data/plugins/…` 下，往上数是 plugins，不是 `core/data`，必然推错。
      用 `data_dir`（= `plugin_data/astrbot_plugin_seer_expert`）的**兄弟目录**最稳。
    """
    cands = []
    if data_dir:
        d = Path(data_dir)
        # ★ 2026-11-28 真机暴露的 bug：`do_redeem` 收到的 `data_dir` 是 **plugin_data 根**
        #   （`self._data_root = get_astrbot_plugin_data_path()`，`redeem.db` 也就在根下），
        #   而这里原来只按「插件子目录」推：`d.parent / 兄弟插件 / seerapi.sqlite`
        #   → 根传进来就变成 `core/data/astrbot_plugin_seer_info/…`，不存在
        #   → `resolve_names` 拿到空字典 → **所有物品都显示「未知物品（id=…）」**。
        #   两种布局都试，谁先命中用谁（先试根，因为那是运行时的真实形态）。
        cands.append(d / "astrbot_plugin_seer_info" / "seerapi.sqlite")
        cands.append(d.parent / "astrbot_plugin_seer_info" / "seerapi.sqlite")
    inst = os.environ.get("ASTRBOT_INSTANCE")
    if inst:
        cands.append(Path(inst) / "core/data/plugin_data"
                     / "astrbot_plugin_seer_info" / "seerapi.sqlite")
    cands.append(Path(__file__).resolve().parents[2] / "dist" / "data" / "seerapi.sqlite")
    return next((p for p in cands if p.is_file()), None)


def _pick_small_ids(u, data_dir=None) -> list[tuple[int, int]]:
    """4549 抠不出标准物品时，用「库里真有这个 id」反过来认**小 id**（皮肤 / 精灵）。

    ★ 为什么需要这么绕（2026-11-28）：
      `_xm.redeem._pick_items` 的扫描下限是 **1000**（为了不把 body 里的填充位当成物品），
      而 `pet_skin.id` 只到 **893**、老精灵 id 也可能 <1000 —— 皮肤/精灵兑换码
      **即使收到了 4549，也一个 id 都抠不出来**，最后显示「服务端没给物品清单」。
      把下限直接降到 1 会错位：`[0,0,0,0,1,500,1,...]` 会先命中 `(1,500)`。
      所以改成：**不猜偏移，拿库里的真实 id 去对** —— 只有「这个数字在
      item/mintmark/pet_skin/pet 里真有」，并且紧跟着一个合理数量，才认。

    Args:
        u: `4549` 的原始 u32 数组（`redeem()` 返回里的 `items`）。
        data_dir: 用来找 seerapi.sqlite。

    Returns:
        `[(id, qty), ...]`，只含有名字的那些、且只取 <1000 的（≥1000 的归 _pick_items）。
    """
    if not u:
        return []
    cands = []
    for i in range(len(u) - 1):
        idv, qty = u[i], u[i + 1]
        if 1 <= idv < 1000 and 1 <= qty <= 999:
            cands.append((idv, qty))
    if not cands:
        return []
    try:
        _R = _xm_redeem()
        names = _R.resolve_names([c[0] for c in cands], _seerapi_db(data_dir))
    except Exception:      # noqa: BLE001
        return []
    hit = [(i, q) for i, q in cands if i in names]
    if not hit:
        return []
    # ★ 镜像消歧（2026-11-28，验「闪耀探险家·嗒啦啦」时发现的）：
    #   body 里数量位和 id 位长得一模一样，所以 `(1, 841)` 和 `(841, 1)` 会**同时**命中
    #   （1 = 赛尔豆 在 item 表，841 = 该皮肤 在 pet_skin 表）。
    #   真品数量几乎总是 1，所以镜像对里取「id 大、qty 小」那个，另一个丢掉。
    hit_set = set(hit)
    out = []
    for i, q in hit:
        if (q, i) in hit_set and q > i:
            continue        # 这一对是 (数量, id) 方向，丢
        out.append((i, q))
    return out


def _pick_pet_grant(u, data_dir=None) -> int | None:
    """认「**获得精灵**」的 4549 body，返回精灵 id（认不出返回 None）。

    ★ 2026-11-28 首次抓到实测样本（鱼片的嗒啦啦码，在 bot 服务号上换的）：

    ```
    物品包：[0, 2, 300066, 1, 300917, 1, 0, 0, 0, 0, 0, 0]      ← [0, N, id, qty, ...]
    物品包：[0, 0, 0, 0, 1, 40817, 1, 0, 0, 0]
    精灵包：[0, 0, 1795819246, 4760, 0, 0, 0, 0]                  ← [0, 0, 时间戳, 精灵id, 0...]
                      └ 时间戳 ┘  └ 嗒啦啦 ┘        没有"数量"这一项
    ```

    所以物品那套 `(id, qty)` 扫描**永远抠不出精灵**（时间戳 17 亿超出 id 上限，
    `(4760, 0)` 的数量又是 0）。这里用形状认：**第 3 位是 Unix 时间戳（>1e9）、
    第 4 位是个正数、后面全 0** —— 物品包的第 3 位是小整数，不会撞。
    最后再拿库里核对一次「这个 id 真的是精灵」，避免误判。

    Args:
        u: 4549 的原始 u32 数组。
        data_dir: 用来找 seerapi.sqlite 核对精灵 id。

    Returns:
        精灵 id；不是精灵包或库里没有就 None。
    """
    if not u or len(u) < 4:
        return None
    ts, pid = u[2], u[3]
    if ts <= 1_000_000_000 or pid <= 0:
        return None
    if any(x for x in u[4:]):
        return None                      # 后面还有非 0 → 不是这个形状
    try:
        _R = _xm_redeem()
        names = _R.resolve_names([pid], _seerapi_db(data_dir))
    except Exception:      # noqa: BLE001
        return None
    info = names.get(pid) or {}
    return pid if info.get("from") == "pet" else None


def _fmt_items(item_ids, data_dir=None, raw=None) -> list[str]:
    """把 (id, 数量) 翻成「名字 ×数量」，翻不出来就照实报 ID。

    Args:
        raw: 4549 的原始 u32 数组。给了就在 `item_ids` 为空时依次尝试
             ① 小 id 反查（皮肤）② 精灵包形状（获得精灵）。
    """
    pet_id = None
    if raw:
        # ★ 2026-11-28（鱼片问「一个码里多种道具+刻印能不能检测」时翻出来的坑）：
        #   原来这里是 `if not item_ids and raw:` —— 只在**一个都没抠到**时才去捞小 id。
        #   可兑换码经常是混着的（道具 id ≥1000 + 皮肤 id <1000），道具那边抠到了，
        #   皮肤这条就被整段跳过 → 少报一样东西。所以改成**两条路的结果合并**。
        merged = list(item_ids or [])
        seen = {i for i, _ in merged}
        for i, q in _pick_small_ids(raw, data_dir):
            if i not in seen:
                merged.append((i, q))
                seen.add(i)
        item_ids = merged
        if not item_ids:
            pet_id = _pick_pet_grant(raw, data_dir)
            if pet_id:
                item_ids = [(pet_id, 1)]
    if not item_ids:
        return []
    try:
        _R = _xm_redeem()
        names = _R.resolve_names([i for i, _ in item_ids], _seerapi_db(data_dir))
    except Exception:      # noqa: BLE001
        names = {}
    out = []
    for i, qty in item_ids:
        info = names.get(i)
        if i == pet_id and info:
            # 精灵包是**形状**认出来的（时间戳 + 精灵 id + 全 0），且拿库核过，
            # 不存在「疑似」的歧义 —— 直接说获得，别绕
            out.append(f"**获得精灵**「{info['name']}」（id={i}）")
            continue
        if info:
            src = info.get("from")
            if src in ("pet_skin", "pet"):
                # ★ 兜底匹配（皮肤 / 精灵）必须标「疑似」：这三张表的 id 空间互相重叠
                #   （item id=1 是赛尔豆，pet_skin id=1 是皮肤，pet id=1 是盖亚），
                #   单凭一个数字没法百分百确定是哪张表的，别替用户把话说死。
                what = "皮肤" if src == "pet_skin" else "精灵"
                extra = f"，精灵 {info['pet']}" if info.get("pet") else ""
                out.append(f"{qty} 个 · 疑似**{what}**「{info['name']}」（id={i}{extra}）")
            else:
                desc = f"（{info['desc']}）" if info.get("desc") else ""
                out.append(f"{info['name']} ×{qty}{desc}")
        else:
            out.append(f"未知物品（id={i}）×{qty}")
    return out


def format_redeem_result(r: dict, use_mmid, data_dir) -> str:
    """把协议层的返回翻成回话 —— **纯函数，能单测**。

    ★ 2026-11-28：判定按 `_xm/redeem.py` 的文档来，别自己发明一遍。
      文档第 23-28 行写死：「判成功只看 4549（获得物品包）；**300 只是通用提示，
      不能拿它当失败判据** —— 成功那两次里有一次也带回 8015[0,300]」。
      而原来这里是 `if r.get("tip") is not None: return "码无效/已用过"`，
      等于把文档明令禁止的判据又用了一遍。
      2026-11-28 06:22 栽在这：鱼片换**皮肤兑换码**，皮肤确实到账，
      但没收到 4549（皮肤可能不发物品包）+ 带回 300 → bot 报「码无效 / 已用过」。

    Args:
        r: `_xm.redeem()` 的返回：{"ok", "items", "item_ids", "codes", "tip", "note"}
        use_mmid: 用的米米号（只用于话术）
        data_dir: 用来查物品名

    Returns:
        发到群里的文本。
    """
    codes = list(r.get("codes") or [])
    tip = r.get("tip")

    if r.get("ok"):
        items = _fmt_items(r.get("item_ids") or [], data_dir, raw=r.get("items"))
        body = "\n".join(f"· {x}" for x in items) if items else "（服务端没给物品清单）"
        return f"✅ {use_mmid} 兑换成功\n{body}"

    # 连包都没回：这才是真·没受理
    if tip is None and not codes:
        return (f"❌ {use_mmid} 兑换没有回应：服务端连包都没回（码可能没被受理）。\n"
                f"隔一会儿再试一次；一直这样就喊我，我拿日志查。")

    tail = ("**请上号看一眼有没有到账** —— 到了就不用管这条；没到再喊我，"
            "我拿这次日志查。\n（这条已经记进日志，报错时把时间告我就能对上）")
    # 服务端给过原始数字（只是没认出格式）→ 附上，方便人工判读
    _raw = list(r.get("items") or [])
    rawnote = f"\n· 服务端原始数字 {_raw}（没认出格式，可能是脚本/皮肤）" if _raw else ""
    if tip == 0:
        # 0 = 服务端明确回「成功」提示，只是没给物品清单（皮肤/称号这类可能如此）
        return (f"✅ {use_mmid} 兑换请求成功（服务端提示码 0），只是没给物品清单。\n"
                f"· 收到的命令 {codes or '（无）'}{rawnote}\n"
                f"上号确认一下外观/称号有没有到 —— 一般已经到账了。")

    return (f"⚠️ {use_mmid} 没收到「获得物品」包，但这**不代表兑换失败**：\n"
            f"· 服务端提示码 **{tip}**｜收到的命令 {codes or '（无）'}{rawnote}\n"
            f"· 实测记录里 300 只是通用提示，**成功的那次也带着它**；"
            f"皮肤类可能根本不发物品包\n" + tail)


def format_traces(recs: list[dict]) -> str:
    """把记录列表压成几行给人看（码做掩码，原始包不念给群友）。"""
    if not recs:
        return "还没有兑换记录（这个文件从 2026-11-28 才开始记）。"
    lines = [f"最近的兑换记录（{len(recs)} 条）："]
    for r in recs:
        if r.get("ok"):
            mark = "✅ 成功"
        elif r.get("tip") is not None:
            mark = "⚠️ 没收到物品包"
        else:
            mark = "❌ 没回应"
        code = str(r.get("code") or "")
        mask = (code[:4] + "…" + code[-2:]) if len(code) > 7 else code
        # 只取「· 拿到了什么」那几行；「服务端提示码 …」这种技术行不给群友看
        detail = [ln.strip().lstrip("·").strip()
                  for ln in str(r.get("reply") or "").splitlines()
                  if ln.strip().startswith("·") and "服务端" not in ln]
        d = "；".join(detail) or (r.get("note") or "—")
        lines.append(f"· {r.get('ts')}｜{r.get('mmid')}｜{mark}｜{d}｜码 {mask}")
    return "\n".join(lines)


async def do_redeem(data_dir, qq: str, code: str, mmid: int | None = None) -> str:
    """真正干活：查在线 → 登录他的号 → 兑换 → 拼回话。

    Args:
        data_dir: 插件的 plugin_data 目录（`redeem.db` 在这）。
        qq: **发指令那个人的 QQ 号** —— 调用方必须已经确认他就是绑定本人。
        code: 兑换码原文。
        mmid: 指定用哪个号；None = 默认号。

    Returns:
        直接发到群里的文本。
    """
    got = get_bind(data_dir, qq, mmid)
    if not got:
        if mmid is None:
            return ("你还没绑定账号。私聊我发：`/绑定 米米号 密码`，"
                    "绑完在群里喊 `/兑换 兑换码` 就行。")
        return (f"你名下没有绑 {mmid} 这个号。"
                f"已绑的：/我的号 看一下；要加就私聊 `/绑定 {mmid} 密码`。")
    use_mmid, pwd = got

    # ── ① 先查在线：在线就让他先退游戏，不然一登录就把他挤掉 ──
    try:
        from .seer_online import query_online_async
    except Exception:      # noqa: BLE001
        query_online_async = None      # type: ignore[assignment]
    if query_online_async is not None:
        try:
            prof = await query_online_async(use_mmid)
            if getattr(prof, "online", False):
                return (f"你的号 {use_mmid} **现在在线** —— 先在游戏里退出来，"
                        f"不然我一登录就把你挤下线了。退了再喊我。")
        except Exception:      # noqa: BLE001
            # 查不到在线状态不阻断，但要说一句（可能是查询号自己出问题）
            pass

    # ── ② 登录他的号去换（同步 socket，丢线程里跑）──
    try:
        _R = _xm_redeem()
    except Exception as e:      # noqa: BLE001
        return f"兑换模块加载失败：{type(e).__name__}: {e}"
    try:
        r = await asyncio.to_thread(_R.redeem, str(use_mmid), pwd, code, 8.0)
    except Exception as e:      # noqa: BLE001
        # 登录挂了（密码错 / 网络 / 服务器）—— 这时**码根本没发出去**，没损失
        msg = str(e)
        low = msg.lower()
        if "密码" in msg or "password" in low:
            return (f"❌ {use_mmid} 登录失败：**用户名或密码错误**。\n"
                    f"密码填错了就私聊重新发 `/绑定 {use_mmid} 密码`。码没动。")
        return (f"❌ {use_mmid} 登录失败：{type(e).__name__}: {msg}\n"
                f"（码没动，可以隔一会儿再试）")

    # ★ 2026-11-28：判定按 `_xm/redeem.py` 的文档来，别再自己发明一遍。
    #   文档第 23-28 行写死：「判成功只看 4549（获得物品包）；**300 只是通用提示，
    #   不能拿它当失败判据** —— 成功那两次里有一次也带回 8015[0,300]」。
    #   而这里原来的写法是 `if r.get("tip") is not None: return "码无效/已用过"`，
    #   等于把文档明令禁止的判据又用了一遍。
    #   2026-11-28 06:22 实测栽在这：鱼片换**皮肤兑换码**，皮肤确实到账，
    #   但因为没收到 4549（皮肤可能根本不发"获得物品"包）+ 带回 300，
    #   bot 却报「❌ 兑换失败：码无效 / 已用过」。
    #   另外这也是文档第 42-49 行那个坑的复发风险点：丢帧同样会让 4549 收不到。
    logger.info("[兑换] 号=%s 收到的命令=%s 提示码=%s 物品=%s 原始包=%s",
                use_mmid, list(r.get("codes") or []), r.get("tip"),
                r.get("item_ids"), r.get("items"))
    text = format_redeem_result(r, use_mmid, data_dir)
    # ★ 2026-11-28：把完整结果落盘（含原始包）。写失败不影响兑换结果。
    try:
        append_trace(data_dir, mmid=use_mmid, code=code, result=r, reply=text)
    except Exception as exc:      # noqa: BLE001
        logger.warning("[兑换] 写记录失败（不影响兑换）：%s", exc)
    return text
