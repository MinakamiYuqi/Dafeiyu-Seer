"""从「火の辞典」的更新仓库同步数据包（只下数据库，不含图片）。

已修复：
1. 下载前先比对本地 `.version`，版本号一致且文件完好则直接跳过（避免每 24h 重复全量下载）；
2. 备份自动轮转，每个库最多保留 BACKUP_KEEP=3 份 `.bak-*`（根治 2.94 GB 磁盘泄漏）；
3. 默认启用 HTTPS 证书校验（仅当环境变量 SEER_MANUAL_INSECURE_SSL=1 时放开）；
4. 批量拉图标复用同一会话并并发限流。
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import time

import aiohttp

try:
    from .net_proxy import make_session, probe_proxy_async
except ImportError:  # pragma: no cover
    from net_proxy import make_session, probe_proxy_async

logger = logging.getLogger(__name__)

TREE_URL = "https://cnb.cool/SeerFire/update_cnb/-/tree/main/generated_files/db"
RAW_BASE = "https://cnb.cool/SeerFire/update_cnb/-/git/raw/main/generated_files/db"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
    )
}
PATTERN = re.compile(r"([A-Za-z_]+)_(\d{14})\.db")
ASSET_BASE = (
    "https://cnb.cool/SeerAPI/seer-unity-assets/-/git/raw/main/"
    "newseer/assets/art/ui/assets/battleeffect/abnormal"
)
WANTED = (
    "effectDes", "pets", "moves", "effectIcon", "buff", "effectInfo",
    "pvp", "skillTypes",
    "mintmark", "effectag", "effectbuff", "petEffectIcon",
    "rich_text_tree", "skill_effect", "te_xing",
)
BACKUP_KEEP = 3


def _ssl_verify() -> bool:
    return os.environ.get("SEER_MANUAL_INSECURE_SSL", "").strip() not in ("1", "true", "yes")


def _validate_db_bytes(data: bytes) -> tuple[bool, str]:
    """下载内容落盘前验货：能否解析、有没有表、行数是否合理。"""
    if len(data) < 4096:
        return False, f"too small ({len(data)} bytes)"
    tmp = ""
    try:
        fd, tmp = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        with open(tmp, "wb") as f:
            f.write(data)
        con = sqlite3.connect(f"file:{tmp}?mode=ro", uri=True)
        try:
            tables = [
                r[0]
                for r in con.execute(
                    "select name from sqlite_master where type='table'"
                ).fetchall()
            ]
            if not tables:
                return False, "no tables"
            total = 0
            for t in tables:
                total += con.execute(f"select count(*) from [{t}]").fetchone()[0]
            if total == 0:
                return False, "all tables empty"
            if con.execute("pragma integrity_check").fetchone()[0] != "ok":
                return False, "integrity check failed"
        finally:
            con.close()
        return True, ""
    except Exception as exc:  # noqa: BLE001
        return False, f"invalid sqlite: {exc}"
    finally:
        if tmp and os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def _read_version(dest: str) -> str:
    vp = dest + ".version"
    if not os.path.isfile(vp):
        return ""
    try:
        with open(vp, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def _backup_and_prune(dest: str, keep: int = BACKUP_KEEP) -> None:
    """Create timestamped backup and prune old `.bak-*` for this DB."""
    if not os.path.isfile(dest):
        return
    backup = dest + time.strftime(".bak-%Y%m%d-%H%M%S")
    try:
        shutil.copy2(dest, backup)
    except OSError as exc:
        logger.warning("[manual_sync] %s 备份失败（%s），本次仍会覆盖", os.path.basename(dest), exc)
        return

    parent = os.path.dirname(dest)
    base = os.path.basename(dest)
    olds = sorted(
        (
            os.path.join(parent, n)
            for n in os.listdir(parent)
            if n.startswith(base + ".bak-")
        ),
        key=os.path.getmtime,
        reverse=True,
    )
    for extra in olds[keep:]:
        try:
            os.unlink(extra)
        except OSError:
            pass


async def _make_session() -> aiohttp.ClientSession:
    proxy = await probe_proxy_async("SEER_SYNC_PROXY")
    return make_session(headers=HEADERS, proxy=proxy, ssl_verify=_ssl_verify())


async def latest_files(names: tuple[str, ...] = WANTED) -> dict[str, str]:
    """返回 {前缀: 最新文件名}。"""
    session = await _make_session()
    async with session:
        async with session.get(TREE_URL, timeout=aiohttp.ClientTimeout(total=30)) as resp:
            if resp.status != 200:
                raise RuntimeError(f"仓库页面返回 {resp.status}")
            html = await resp.text()
    pairs = PATTERN.findall(html)
    best: dict[str, tuple[str, str]] = {}
    for prefix, stamp in pairs:
        if names and prefix not in names:
            continue
        if prefix not in best or stamp > best[prefix][1]:
            best[prefix] = (f"{prefix}_{stamp}.db", stamp)
    return {k: v[0] for k, v in best.items()}


async def sync(
    db_dir: str,
    names: tuple[str, ...] = WANTED,
    force: bool = False,
) -> dict[str, str]:
    """下载最新数据库到 db_dir，返回 {前缀: 状态}。版本号未变自动跳过。"""
    os.makedirs(db_dir, exist_ok=True)
    files = await latest_files(names)
    result: dict[str, str] = {}
    session = await _make_session()
    async with session:
        for prefix, filename in files.items():
            dest = os.path.join(db_dir, f"{prefix}.db")
            try:
                # 版本号未变且本地文件完好 → 跳过下载与无意义备份
                if (
                    not force
                    and os.path.isfile(dest)
                    and os.path.getsize(dest) >= 4096
                    and _read_version(dest) == filename
                ):
                    result[prefix] = f"已是最新 ({filename})"
                    continue

                async with session.get(
                    f"{RAW_BASE}/{filename}",
                    timeout=aiohttp.ClientTimeout(total=120),
                ) as resp:
                    if resp.status != 200:
                        result[prefix] = f"HTTP {resp.status}"
                        continue
                    data = await resp.read()

                ok, why = await asyncio.to_thread(_validate_db_bytes, data)
                if not ok:
                    result[prefix] = f"丢弃（{why}）"
                    continue

                if os.path.isfile(dest):
                    await asyncio.to_thread(_backup_and_prune, dest, BACKUP_KEEP)

                def _atomic_write(path: str, blob: bytes) -> None:
                    tmp = path + ".tmp"
                    with open(tmp, "wb") as f:
                        f.write(blob)
                    os.replace(tmp, path)

                await asyncio.to_thread(_atomic_write, dest, data)
                try:
                    with open(dest + ".version", "w", encoding="utf-8") as vf:
                        vf.write(filename)
                except OSError as exc:
                    logger.warning("[manual_sync] %s 版本旁注写入失败: %s", prefix, exc)
                result[prefix] = f"{filename} ({len(data) // 1024} KB)"
            except Exception as exc:  # noqa: BLE001
                result[prefix] = f"失败 {exc}"
    return result


async def fetch_icon(
    icon_id: int,
    dest_dir: str,
    session: aiohttp.ClientSession | None = None,
) -> str:
    """下载单个异常状态图标，已存在就跳过。返回本地路径或空串。"""
    path = os.path.join(dest_dir, f"abnormal_{icon_id}.png")
    if os.path.isfile(path) and os.path.getsize(path) > 0:
        return path
    os.makedirs(dest_dir, exist_ok=True)
    own_session = session is None
    sess = session or await _make_session()
    try:
        async with sess.get(
            f"{ASSET_BASE}/{icon_id}.png",
            timeout=aiohttp.ClientTimeout(total=30),
        ) as resp:
            if resp.status != 200:
                return ""
            data = await resp.read()
        if len(data) < 100:
            return ""
        await asyncio.to_thread(Path_write_bytes, path, data)
        return path
    except Exception:  # noqa: BLE001
        return ""
    finally:
        if own_session:
            await sess.close()


def Path_write_bytes(path: str, data: bytes) -> None:
    with open(path, "wb") as f:
        f.write(data)


async def fetch_icons(icon_ids: list[int], dest_dir: str) -> tuple[int, int]:
    """批量并发下载（限流 8 并发），返回 (成功数, 尝试数)。"""
    if not icon_ids:
        return 0, 0
    sem = asyncio.Semaphore(8)
    session = await _make_session()
    async with session:
        async def _one(iid: int) -> bool:
            async with sem:
                return bool(await fetch_icon(iid, dest_dir, session=session))

        results = await asyncio.gather(*(_one(i) for i in icon_ids), return_exceptions=True)
    ok = sum(1 for r in results if r is True)
    return ok, len(icon_ids)
