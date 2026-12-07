# -*- coding: utf-8 -*-
"""拉取并读取 GitHub 上的 arena_share.db（脱敏聚合库）。

**解决什么**

  `export_share.py` 把 arena.db 脱敏导出 → `publish_share.py` 发到 GitHub Release，
  但**插件端从来没有去拉过**。结果：数据发出去了，没装监控的人却拿不到 ——
  他得自己下库、自己开 sqlite、自己啃字段名。

  这个模块补上后半截：下载、校验、读取，三样都在这。

**口径纪律（跟 export_share.py 的 meta 对齐，别自己发明）**

  ★ `share_pets.matches` 是「**该精灵所在阵容的累计场次**」，**不是出场次数**。
    carry 表按 (号, 批次, 套装) 一批记 12 条，每只精灵各记一次该批场次，
    所以各精灵场次之和 ≈ 总场次的 10 倍。

    回答「这只强不强」只认 `win_rate` / `delta`（相对大盘的百分点差），
    样本量只看 `matches` 够不够大。**永远不要把它当出场次数报给群友。**

**跟本地 arena.db 的关系**

  两套数据**不能互相替代**，schema 完全不同：
    arena.db     → 明细（matches / carry，按 uid 分），能答「某个号昨天打得怎样」
    arena_share  → 聚合（按精灵/套装/日），能答「这周什么套装强」，答不了个人战绩
  所以这里的函数是**降级数据源**，不是替换品。本地 arena.db 存在时优先用它。

用法：
    & $v _re/... (插件内部) await sync_share(data_dir)     # 下载/校验
    share_sync.read_meta(data_dir)                        # 本地库是哪一版
    share_sync.top_pets(data_dir, 10)                     # 高频精灵
    share_sync.pet_stats(data_dir, 3432)                  # 单只精灵
"""
from __future__ import annotations

import hashlib
import logging
import os
import socket
import sqlite3
import tempfile
from pathlib import Path
from typing import Any

logger = logging.getLogger("astrbot_plugin_seer_expert.share_sync")

# data-latest 是滚动 tag，每次发版覆盖 —— 所以不能靠 ETag，靠体积 + 表结构校验
SHARE_URL = (
    "https://github.com/MinakamiYuqi/Dafeiyu-Seer/releases/download/"
    "data-latest/arena_share.db"
)
DB_NAME = "arena_share.db"
REQUIRED_TABLES = ("share_daily", "share_suits", "share_pets", "share_meta")

# 口径说明：所有对外文案都从这里取，避免各处自己编一句
NOTE_MATCHES = (
    "matches 是「该精灵所在阵容的累计场次」，不是出场次数 —— "
    "同一批对局会计入多只精灵，看强弱只认 win_rate / delta"
)


def share_db_path(data_dir: str) -> Path:
    """分享库落盘位置（跟 arena.db 同一个 plugin_data 目录）。"""
    return Path(data_dir) / DB_NAME


# ---------------------------------------------------------------- 网络侧

def _probe_proxy() -> str | None:
    """探测本机代理。aiohttp **不读系统代理**（同 data_sync 的坑，2026-11-24）。"""
    for port in (7890, 7891, 10809):
        s = socket.socket()
        s.settimeout(0.2)
        try:
            s.connect(("127.0.0.1", port))
            return f"http://127.0.0.1:{port}"
        except OSError:
            continue
        finally:
            s.close()
    return None


def _looks_like_sqlite(path: str | Path) -> bool:
    """头 16 字节判 sqlite。

    ★ 这条不是洁癖：代理挂了 / 被墙时 GitHub 会回一个 HTML 错误页（200 也可能是
      Cloudflare 的挑战页），直接落盘就是个 4KB 的假库，之后所有查询都报
      "no such table" —— 比下载失败更难查。
    """
    try:
        with open(path, "rb") as f:
            return f.read(16).startswith(b"SQLite format 3\x00")
    except OSError:
        return False


def _table_names(path: str | Path) -> list[str]:
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return [r[0] for r in con.execute(
            "select name from sqlite_master where type='table'")]
    finally:
        con.close()


async def sync_share(
    data_dir: str,
    *,
    url: str = SHARE_URL,
    force: bool = False,
    timeout: int = 90,
) -> dict[str, Any]:
    """下载分享库到 data_dir，校验通过才替换旧的。

    Args:
        data_dir: plugin_data 下的插件数据目录
        url: 分享库地址（默认 data-latest 的 Release 附件）
        force: True = 忽略体积相同直接重下
        timeout: 单次请求总超时秒数

    Returns:
        {"ok": bool, "skipped": bool, "size": int, "path": str, "reason": str}
        skipped=True 表示远端体积跟本地一致，没重下（正常情况）
    """
    try:
        import aiohttp
    except ImportError:  # pragma: no cover - 框架里必有
        return {"ok": False, "reason": "缺 aiohttp"}

    dest = share_db_path(data_dir)
    dest.parent.mkdir(parents=True, exist_ok=True)
    headers = {"User-Agent": "astrbot-plugin-seer-expert"}
    proxy = _probe_proxy()
    if proxy:
        logger.info("[share_sync] 走本地代理 %s", proxy)

    # 判定"要不要更新"的两道闸（都试过才这么写）：
    #   ① HEAD 拿 Content-Length —— **不行**：GitHub Release 会 302 到 release-assets，
    #      HEAD 拿不到长度（0），"比体积"这条判据直接失效。
    #   ② ETag + If-None-Match —— **也不行**：release-assets 不吐 ETag，永远 200。
    #   所以最终用 ③：下完算 sha256，跟本地一致就丢掉不替换。
    #   48KB 每次都下，流量可忽略；省掉的是"无谓写盘 + mtime 抖动"，
    #   以及让 status 能老实说"已是最新"。
    try:
        async with aiohttp.ClientSession(headers=headers, proxy=proxy) as sess:
            # ① 下到同目录的 .part，校验过才原子替换
            fd, tmp = tempfile.mkstemp(dir=str(dest.parent), suffix=".part")
            os.close(fd)
            digest = hashlib.sha256()
            got = 0
            try:
                async with sess.get(
                    url, timeout=aiohttp.ClientTimeout(total=timeout)
                ) as r:
                    if r.status != 200:
                        return {"ok": False, "reason": f"GET {r.status}"}
                    with open(tmp, "wb") as f:
                        async for chunk in r.content.iter_chunked(65536):
                            f.write(chunk)
                            digest.update(chunk)
                            got += len(chunk)

                if not _looks_like_sqlite(tmp):
                    return {"ok": False,
                            "reason": f"下到的不是 sqlite（{got} 字节，可能是错误页）"}
                tables = _table_names(tmp)
                missing = [t for t in REQUIRED_TABLES if t not in tables]
                if missing:
                    return {"ok": False, "reason": f"缺表 {missing}"}

                # ② 内容没变就不替换（省一次写盘，状态也说得清）
                if dest.is_file() and not force:
                    try:
                        old = hashlib.sha256(dest.read_bytes()).hexdigest()
                    except OSError:
                        old = ""
                    if old and old == digest.hexdigest():
                        return {"ok": True, "skipped": True, "reason": "内容未变",
                                "size": got, "sha256": old, "path": str(dest)}

                os.replace(tmp, dest)
            finally:
                if os.path.exists(tmp):
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
    except Exception as exc:  # noqa: BLE001 - 网络问题不该把插件带崩
        logger.warning("[share_sync] 同步失败：%s", exc)
        return {"ok": False, "reason": str(exc)[:200]}

    logger.info("[share_sync] 已更新 %s（%d KB，%s）",
                dest.name, got // 1024, digest.hexdigest()[:12])
    return {"ok": True, "skipped": False, "size": got,
            "sha256": digest.hexdigest(), "path": str(dest)}


# ---------------------------------------------------------------- 读取侧

def _ro(data_dir: str) -> sqlite3.Connection | None:
    """只读连接；库不存在返回 None（调用方给提示，别抛）。"""
    p = share_db_path(data_dir)
    if not p.is_file():
        return None
    try:
        return sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    except sqlite3.Error:
        return None


def read_meta(data_dir: str) -> dict[str, str]:
    """读 share_meta（版本 / 生成时间 / 口径 / 样本量）。库不存在返回 {}。"""
    con = _ro(data_dir)
    if con is None:
        return {}
    try:
        return dict(con.execute("select key, value from share_meta"))
    except sqlite3.Error:
        return {}
    finally:
        con.close()


def top_pets(data_dir: str, limit: int = 10) -> list[dict[str, Any]]:
    """按累计场次排的高频精灵（不是"出场次数"，见 NOTE_MATCHES）。"""
    con = _ro(data_dir)
    if con is None:
        return []
    try:
        rows = con.execute(
            "select monster_id, matches, wins, win_rate, delta "
            "from share_pets order by matches desc limit ?", (int(limit),)
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        con.close()
    return [
        {"monster_id": r[0], "matches": r[1], "wins": r[2],
         "win_rate": r[3], "delta": r[4]}
        for r in rows
    ]


def pet_stats(data_dir: str, monster_id: int) -> dict[str, Any] | None:
    """单只精灵的聚合战绩。样本不足（<5 场）的精灵导出时就被剔掉了，这里返回 None。"""
    con = _ro(data_dir)
    if con is None:
        return None
    try:
        r = con.execute(
            "select monster_id, matches, wins, win_rate, delta "
            "from share_pets where monster_id = ?", (int(monster_id),)
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        con.close()
    if not r:
        return None
    return {"monster_id": r[0], "matches": r[1], "wins": r[2],
            "win_rate": r[3], "delta": r[4]}


def suit_stats(data_dir: str, limit: int = 10) -> list[dict[str, Any]]:
    """套装维度的胜率（一条 = 一批同套装的连续对局）。"""
    con = _ro(data_dir)
    if con is None:
        return []
    try:
        rows = con.execute(
            "select suit_name, matches, wins, win_rate, delta "
            "from share_suits order by matches desc limit ?", (int(limit),)
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        con.close()
    return [
        {"suit_name": r[0], "matches": r[1], "wins": r[2],
         "win_rate": r[3], "delta": r[4]}
        for r in rows
    ]


def daily(data_dir: str, days: int = 14) -> list[dict[str, Any]]:
    """最近 N 天的大盘（matches / wins / players）。"""
    con = _ro(data_dir)
    if con is None:
        return []
    try:
        rows = con.execute(
            "select date, matches, wins, players from share_daily "
            "order by date desc limit ?", (int(days),)
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        con.close()
    out = [{"date": r[0], "matches": r[1], "wins": r[2], "players": r[3]}
           for r in rows]
    out.reverse()  # 时间正序，给图/文字都顺手
    return out


def status(data_dir: str) -> dict[str, Any]:
    """本地分享库状态：在不在、哪一版、多少量。给 `/分享库` 和排查用。"""
    p = share_db_path(data_dir)
    if not p.is_file():
        return {"exists": False, "path": str(p)}
    meta = read_meta(data_dir)
    return {
        "exists": True,
        "path": str(p),
        "size": p.stat().st_size,
        "version": meta.get("version", "?"),
        "generated_at": meta.get("generated_at_cn") or meta.get("generated_at", "?"),
        "days": meta.get("day_count"),
        "pets": meta.get("pet_count"),
        "suits": meta.get("suit_count"),
        "source_matches": meta.get("source_matches"),
        "attribution_rate": meta.get("attribution_rate"),
        "baseline_win_rate": meta.get("baseline_win_rate"),
    }


def format_status(data_dir: str) -> str:
    """一行状态摘要（给人看的）。"""
    st = status(data_dir)
    if not st.get("exists"):
        return "本地还没有分享库（跑一次同步，或本地 arena.db 已够用）"
    return (
        f"分享库 v{st.get('version')}｜生成于 {st.get('generated_at')}｜"
        f"{st.get('days')} 天 / {st.get('suits')} 套装 / {st.get('pets')} 精灵｜"
        f"{st.get('size', 0) / 1024:.0f} KB"
    )


if __name__ == "__main__":  # pragma: no cover - 手工排障入口
    import argparse
    import asyncio

    ap = argparse.ArgumentParser(description="分享库同步/查看（排障用）")
    ap.add_argument("--data-dir", required=True, help="plugin_data 下的插件目录")
    ap.add_argument("--sync", action="store_true", help="下载并校验")
    ap.add_argument("--force", action="store_true", help="内容未变也强制重下")
    ap.add_argument("--top", type=int, default=5, help="列出高频精灵条数")
    args = ap.parse_args()

    if args.sync:
        print(asyncio.run(sync_share(args.data_dir, force=args.force)))
    print(format_status(args.data_dir))
    for row in top_pets(args.data_dir, args.top):
        wr = row["win_rate"] or 0.0
        dl = row["delta"] or 0.0
        print(f"  #{row['monster_id']}  {row['matches']} 场  "
              f"胜率 {wr:.1%}  delta {dl:+.1%}")
