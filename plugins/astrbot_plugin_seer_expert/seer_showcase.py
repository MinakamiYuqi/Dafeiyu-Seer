# -*- coding: utf-8 -*-
"""个人展示位查询：41298 **mode 5（只读）** → 4 只精灵的配装明细 + 渲染图。

## 为什么单独一个模块

`41298` 和查阵容用的 `41635` 是**两套数据**（2026-11-28 实测零重合）：
  · 41635 = 对战 12 格阵容，刻印只有实例 ID，推不出是哪颗
  · 41298 mode5 = 玩家自己在个人资料页挑出来展示的 4 只，**能给刻印模板 + 等级 + 宝石**
所以「12 格里装了什么刻印」查不到，但「他主页展示的 4 只装了什么」能查。
不要混着宣传。

## ★ 只能用 mode 5

`_re/xm/刻印查询实证-20261120.md` 写明：
`PersonalinformationIdCardPetshow.ShowPet` 用 **mode 4** 是「修改展示位」。
**禁止枚举模式当只读查询**，这里写死 5。

## 字段布局（2026-11-28 用真实回包逐位核过）

136 字节 / 条，34 个 u32：
```
[0] catchTime  [1] petId   [2] skinId  [3] lv    [4] tool_add_hp
[5] dv（天赋）  [6] nature  [7] 特性/其它
[8..13] 学习力 hp,atk,def,sp_atk,sp_def,spd     ← 实测合计 510，确认无误
[14..16] 刻印1 (模板id, 等级, 宝石id)   [17..19] 刻印2   [20..22] 刻印3
[23..33] 位掩码类字段，与面板无关
```
**不含**套装/称号/战队/目镜 —— 所以本模块**不给最终面板六项**，
给了也是错的（会偏小 100+）。要面板得另找接口。
"""
from __future__ import annotations

import sqlite3
import struct
import time
from pathlib import Path
from typing import Any

MODE_READ = 5
REC_SIZE = 136

#: 学习力六项的顺序（实测：合计 510）
EV_KEYS = ("hp", "atk", "def", "sp_atk", "sp_def", "spd")
EV_CN = {"hp": "体力", "atk": "攻击", "def": "防御",
         "sp_atk": "特攻", "sp_def": "特防", "spd": "速度"}


def _seerapi_path() -> Path | None:
    """定位 seerapi.sqlite —— **直接复用 `seer_pvp._seerapi_path()`（唯一实现）**。

    ★ 2026-11-28 坑（bot 第二轮：「名字全是 `#4000` / `未知刻印#42697` / `宝石#1800126`」）：
      这里原来自己拼了一套 `Path(__file__).parent.parent / "plugin_data/..."`。
      工作区布局（插件旁边就是 `plugin_data`）能命中，**运行时布局必然 miss**：
      插件在 `<实例>/core/data/plugins/<插件>/`，往上一级是 `plugins/`，那儿没有 plugin_data
      → 返回 None → `parse_showcase` 的 `con` 是 None → 所有 id→名字的查询全静默降级成 ID。
      `seer_pvp` 那条走 `_find_astrbot_instance()`（env → 向上找 `core/data/plugin_data`），
      能自愈。**路径算法只许留一份**（AGENTS.md 第四节「算法本体只许有一份实现」）。
    """
    try:                                   # 插件内
        from .seer_pvp import _seerapi_path as _pvp_seerapi_path
    except ImportError:                    # 独立脚本 / 测试
        from seer_pvp import _seerapi_path as _pvp_seerapi_path

    try:
        p = Path(_pvp_seerapi_path())
    except Exception:      # noqa: BLE001  纯单测环境里可能定位不到实例
        return None
    return p if p.is_file() else None


def parse_showcase(raw: bytes, db_path: Path | None = None) -> dict[str, Any]:
    """把一个 41298 mode5 的回包解析成结构化 dict（纯函数，可单测）。"""
    if len(raw) < 8:
        raise ValueError(f"41298 回包太短：{len(raw)}")
    if (len(raw) - 8) % REC_SIZE:
        raise ValueError(f"41298 回包长度不是 136 的整数倍：{len(raw)}")
    db = db_path or _seerapi_path()
    if db is None:
        # ★ 不许静默降级成 ID（2026-11-28 就是栽在这儿）：外层看着「查到了 4 只」，
        #   里面全是 `#4000` / `未知刻印#42697` / `宝石#1800126`，群友一个字看不懂，
        #   而且这种降级不会抛错、不会进日志。宁可直接报错。
        raise RuntimeError(
            "找不到 seerapi.sqlite，名字/性格/刻印/宝石都无法翻译"
            "（查 ASTRBOT_INSTANCE，或实例的 core/data/plugin_data/astrbot_plugin_seer_info/）"
        )
    con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)

    def q(sql: str, arg):
        if con is None:
            return None
        try:
            return con.execute(sql, (int(arg),)).fetchone()
        except sqlite3.Error:
            return None

    def name_of_mark(mid):
        r = q("select name from mintmark where id=?", mid)
        return r[0] if r else (f"未知刻印#{mid}" if mid else "")

    def name_of_gem(gid):
        if not gid:
            return ""
        for t in ("gem", "item"):
            r = q(f"select name from {t} where id=?", gid)
            if r:
                return r[0]
        return f"宝石#{gid}"

    def name_of_pet(pid):
        r = q("select name from pet where id=?", pid)
        return r[0] if r else f"#{pid}"

    pets = []
    try:
        for off in range(8, len(raw), REC_SIZE):
            v = struct.unpack_from(">34I", raw, off)
            pid = int(v[1])
            nat = q("select name, coalesce(des,'') from nature where id=?", v[6])
            marks = []
            for i, slot in ((14, "左"), (17, "中"), (20, "右")):
                mid, mlv, gem = int(v[i]), int(v[i + 1]), int(v[i + 2])
                marks.append({
                    "slot": slot,
                    "id": mid,
                    "name": name_of_mark(mid) if mid else "",
                    "lv": mlv,
                    "gem": name_of_gem(gem),
                })
            pets.append({
                "pid": pid,
                "name": name_of_pet(pid),
                "lv": int(v[3]),
                "dv": int(v[5]),                 # 天赋
                "nature": {"id": int(v[6]),
                           "name": nat[0] if nat else f"#{int(v[6])}",
                           "des": nat[1] if nat else ""},
                "ev": {k: int(v[8 + j]) for j, k in enumerate(EV_KEYS)},
                "ev_total": sum(int(v[8 + j]) for j in range(6)),
                "marks": marks,
                "skin_id": int(v[2]),
                "catch_time": int(v[0]),
            })
    finally:
        if con is not None:
            con.close()
    return {"count": len(pets), "pets": pets}


def query_showcase_sync(target: int, account: str | None = None,
                        password: str | None = None) -> dict[str, Any]:
    """用服务号查某个号「个人资料页展示的 4 只」配装。**只读 mode 5**。"""
    try:                                   # 插件内（AstrBot 用 data.plugins.* 导入）
        from .seer_pvp import _creds, _import_headless, _Reader
    except ImportError:                    # 独立脚本 / 测试
        from seer_pvp import _creds, _import_headless, _Reader

    a, p = _creds(account, password)
    h = _import_headless()
    sock, ser, uid = h.login(str(a), str(p))
    try:
        sock.sendall(h.pack(41298, uid, struct.pack(">IIII", MODE_READ, target, 0, 0), ser))
        raw = _Reader(sock).response(41298, timeout=10)
    finally:
        sock.close()

    out = {"target": int(target), "queriedAt": time.time(), "error": None}
    try:
        out.update(parse_showcase(raw))
    except Exception as exc:      # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {exc}"
        out.update({"count": 0, "pets": []})
    return out


def format_showcase(data: dict) -> str:
    """文字版（给 LLM / 群聊用）。查不到的整行不出现，别写「未知」。"""
    if data.get("error"):
        return f"查 {data.get('target')} 的展示位失败：{data['error']}"
    pets = data.get("pets") or []
    if not pets:
        return f"{data.get('target')} 个人资料页没有展示精灵（或对方没设）。"
    lines = [f"【{data.get('target')}】个人资料页展示的 {len(pets)} 只："]
    for i, p in enumerate(pets, 1):
        nat = p.get("nature") or {}
        evs = " ".join(f"{EV_CN[k]}{p['ev'][k]}" for k in EV_KEYS if p["ev"].get(k))
        lines.append(f"{i}. {p['name']}（{p['pid']}）Lv{p['lv']}　天赋{p['dv']}"
                     f"　性格{nat.get('name','')}")
        if evs:
            lines.append(f"   学习力：{evs}（合计 {p.get('ev_total', 0)}）")
        ms = [m for m in (p.get("marks") or []) if m.get("id")]
        if ms:
            parts = []
            for m in ms:
                s = f"{m['slot']}·{m['name']} Lv{m['lv']}"
                if m.get("gem"):
                    s += f"（{m['gem']}）"
                parts.append(s)
            lines.append("   刻印：" + "｜".join(parts))
        else:
            lines.append("   刻印：三槽全空")
    lines.append("（这是**个人资料页展示位**，不是对战 12 格阵容；不含套装/称号，所以不给最终面板）")
    return "\n".join(lines)
