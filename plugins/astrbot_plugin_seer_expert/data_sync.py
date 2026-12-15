# -*- coding: utf-8 -*-
"""seerapi / aliases 两个同步库的下载与更新。

核心铁律（已修复先替换再校验删库 Bug）：
    取远端指纹 → 与本地指纹比对
      ├─ 一致：跳过（不发下载请求、不写冗余备份）
      └─ 不一致：下载到 .tmp → 验货闸门（校验 .tmp）→ 合格后才备份旧库 → 原子替换
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import shutil
import tempfile
import time

import aiohttp

try:
    from .net_proxy import make_session, probe_proxy_async, probe_proxy_sync
except ImportError:  # pragma: no cover - direct script execution
    from net_proxy import make_session, probe_proxy_async, probe_proxy_sync

logger = logging.getLogger(__name__)

# ── 上游地址（改这里就能换源；留空则跳过该类同步）─────────────────
SEERAPI_URL = (
    "https://github.com/Murmansk-Seer/seerapi/releases/download/"
    "seerapi-data-latest/seerapi-data.sqlite"
)
SEERAPI_SHA_URL = SEERAPI_URL + ".sha256"

ALIAS_URL = (
    "https://github.com/Murmansk5000/IronsBot/releases/download/"
    "alias-db-latest/aliases-data.sqlite"
)
ALIAS_SHA_URL = ALIAS_URL + ".sha256"

SEERAPI_INTERVAL_MIN = 60
ALIAS_INTERVAL_MIN = 60

HEADERS = {"User-Agent": "seer-expert/1.0 (+astrbot plugin)"}

# ── 验货闸门参数 ──────────────────────────────────────────────
SEERAPI_MIN_BYTES = 30 * 1024 * 1024      # 完整库约 62MB，不到 30MB 视为残缺
SEERAPI_MIN_PET_ROWS = 1000
SEERAPI_REQUIRED_TABLES = (
    "pet",
    "skill",
    "pet_skin",
    "suit",
    "suit_bonus",
    "pet_special_effect",
)
ALIAS_MIN_BYTES = 30 * 1024   # 实际约 52KB，低于 30KB 视为残缺
BACKUP_KEEP = 3               # 每个库最多保留几份 .bak（避免磁盘膨胀）


def _sync_proxy() -> str:
    return probe_proxy_sync("SEER_SYNC_PROXY")


async def _make_session() -> aiohttp.ClientSession:
    proxy = await probe_proxy_async("SEER_SYNC_PROXY")
    return make_session(headers=HEADERS, proxy=proxy, ssl_verify=True)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _stamp() -> str:
    return time.strftime("%Y%m%d-%H%M%S")


def _backup(db_path: str) -> str | None:
    """覆盖前备份，保留最近 BACKUP_KEEP 份。"""
    if not os.path.isfile(db_path):
        return None
    dst = f"{db_path}.bak-{_stamp()}"
    try:
        shutil.copy2(db_path, dst)
    except OSError as exc:
        logger.warning("[data_sync] 备份失败（继续更新）：%s", exc)
        return None

    parent = os.path.dirname(db_path)
    base = os.path.basename(db_path)
    olds = sorted(
        (
            os.path.join(parent, n)
            for n in os.listdir(parent)
            if n.startswith(base + ".bak-")
        ),
        key=os.path.getmtime,
        reverse=True,
    )
    for extra in olds[BACKUP_KEEP:]:
        try:
            os.unlink(extra)
        except OSError:
            pass
    return dst


def _validate_seerapi(path: str) -> tuple[bool, str]:
    """验货闸门：体积 + 必备表 + pet 行数。不合格整包丢弃。"""
    import sqlite3

    size = os.path.getsize(path)
    if size < SEERAPI_MIN_BYTES:
        return False, f"体积仅 {size/1024/1024:.1f}MB，低于 {SEERAPI_MIN_BYTES/1024/1024:.0f}MB"

    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        return False, f"打不开：{exc}"
    try:
        names = {
            r[0]
            for r in con.execute(
                "select name from sqlite_master where type='table'"
            )
        }
        missing = [t for t in SEERAPI_REQUIRED_TABLES if t not in names]
        if missing:
            return False, f"缺表 {missing}（共 {len(names)} 表）"
        rows = con.execute("select count(*) from pet").fetchone()[0]
        if rows < SEERAPI_MIN_PET_ROWS:
            return False, f"pet 表只有 {rows} 行，低于 {SEERAPI_MIN_PET_ROWS}"
        return True, f"{len(names)} 表 / pet {rows} 行 / {size/1024/1024:.1f}MB"
    except sqlite3.Error as exc:
        return False, f"查询失败：{exc}"
    finally:
        con.close()


def _validate_aliases(path: str) -> tuple[bool, str]:
    import sqlite3

    size = os.path.getsize(path)
    if size < ALIAS_MIN_BYTES:
        return False, f"体积仅 {size/1024:.0f}KB"
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            con.execute("select count(*) from pet_aliases").fetchone()
        finally:
            con.close()
        return True, f"{size/1024:.0f}KB"
    except sqlite3.Error as exc:
        return False, f"校验失败：{exc}"


async def _remote_sha(session: aiohttp.ClientSession, url: str) -> str:
    async with session.get(url, timeout=aiohttp.ClientTimeout(total=30)) as resp:
        resp.raise_for_status()
        text = (await resp.text()).strip()
    return text.split()[0].lower() if text else ""


def _recorded_sha(db_path: str) -> str:
    p = db_path + ".sha256"
    if not os.path.isfile(p):
        return ""
    try:
        with open(p, encoding="utf-8") as f:
            return f.read().strip().split()[0].lower()
    except OSError:
        return ""


def _write_sha(db_path: str, sha: str) -> None:
    try:
        with open(db_path + ".sha256", "w", encoding="utf-8") as f:
            f.write(sha)
    except OSError as exc:
        logger.warning("[data_sync] 指纹落盘失败：%s", exc)


async def _download_to_temp(
    session: aiohttp.ClientSession, url: str, dest_dir: str, timeout_sec: int = 300
) -> str:
    """Download directly to a temp file in dest_dir WITHOUT touching the live DB."""
    timeout = aiohttp.ClientTimeout(total=timeout_sec)
    fd, tmp = tempfile.mkstemp(dir=dest_dir, suffix=".sync.tmp")
    try:
        async with session.get(url, timeout=timeout) as resp:
            resp.raise_for_status()
            with os.fdopen(fd, "wb") as f:
                fd = -1
                async for chunk in resp.content.iter_chunked(256 * 1024):
                    f.write(chunk)
        return tmp
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


async def _sync_one(
    name: str,
    url: str,
    sha_url: str,
    db_path: str,
    validate,
) -> str:
    """单个库的原子安全同步：先校验临时文件，合格后才备份旧库并替换。"""
    if not url:
        return f"{name}: 未配置上游，跳过"
    dest_dir = os.path.dirname(db_path)
    if not os.path.isdir(dest_dir):
        return f"{name}: 目录不存在，跳过"

    tmp_path = ""
    session = await _make_session()
    try:
        async with session:
            try:
                remote = await _remote_sha(session, sha_url)
            except Exception as exc:  # noqa: BLE001
                return f"{name}: 取远端指纹失败（{type(exc).__name__}），跳过"

            if not remote:
                return f"{name}: 远端指纹为空，跳过"

            # 已下载的文件和指纹同时存在才算「已是最新」
            if remote == _recorded_sha(db_path) and os.path.isfile(db_path):
                local = await asyncio.to_thread(_sha256_file, db_path)
                if local == remote:
                    return f"{name}: 已是最新（{remote[:12]}）"
                logger.warning("[data_sync] %s 指纹一致但内容不符，重新下载", name)

            try:
                tmp_path = await _download_to_temp(session, url, dest_dir)
            except Exception as exc:  # noqa: BLE001
                return f"{name}: 下载失败（{type(exc).__name__}: {exc}）"

        # 校验临时文件（绝不提前覆盖线上库！）
        ok, detail = await asyncio.to_thread(validate, tmp_path)
        if not ok:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            logger.error("[data_sync] %s 验货未通过，已丢弃临时文件（旧库完好）：%s", name, detail)
            return f"{name}: 验货未通过（{detail}），已丢弃、保留旧库"

        # 验货通过后，仅在确实需要更新时备份旧库，再原子替换
        if os.path.isfile(db_path):
            await asyncio.to_thread(_backup, db_path)
        await asyncio.to_thread(os.replace, tmp_path, db_path)
        tmp_path = ""
        await asyncio.to_thread(_write_sha, db_path, remote)
        return f"{name}: 已更新 → {detail}"
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


async def sync_seerapi(db_path: str) -> str:
    status = await _sync_one(
        "seerapi", SEERAPI_URL, SEERAPI_SHA_URL, db_path, _validate_seerapi
    )
    logger.info("[data_sync] %s", status)
    return status


async def sync_aliases(db_path: str) -> str:
    status = await _sync_one(
        "aliases", ALIAS_URL, ALIAS_SHA_URL, db_path, _validate_aliases
    )
    logger.info("[data_sync] %s", status)
    return status


async def sync_all(data_dir: str, kb_path: str | None = None) -> dict[str, str]:
    """同步 seerapi.sqlite / aliases.sqlite（仅在远端变化且验货通过后才备份并替换）。

    同步有更新后自动触发一次离线预编译索引构建（不阻断主流程）。
    """
    out: dict[str, str] = {}
    seerapi_path = os.path.join(data_dir, "seerapi.sqlite")
    alias_path = os.path.join(data_dir, "aliases.sqlite")

    out["seerapi"] = await sync_seerapi(seerapi_path)
    out["aliases"] = await sync_aliases(alias_path)

    updated = any("已更新" in v for v in out.values())
    if updated and os.path.isfile(seerapi_path):
        def _rebuild() -> str:
            import sqlite3 as _sq
            try:
                from . import seer_paths as _sp
                from .kb_core.build_index import build_compiled_index
            except ImportError:
                import seer_paths as _sp  # type: ignore[no-redef]
                from kb_core.build_index import build_compiled_index  # type: ignore[no-redef]
            kp = kb_path or str(_sp.plugin_data_dir("astrbot_plugin_seer_expert") / "kb.sqlite")
            if not os.path.isfile(kp):
                return "跳过（kb.sqlite 不存在）"
            con = _sq.connect(kp, timeout=15)
            try:
                res = build_compiled_index(seerapi_path, con, force=True)
                return f"已重建（{res.get('skills', 0)}技能/{res.get('soulmods', 0)}魂印/{res.get('elapsed_ms', 0)}ms）"
            finally:
                con.close()

        try:
            out["index"] = await asyncio.to_thread(_rebuild)
            logger.info("[data_sync] 离线预编译索引：%s", out["index"])
        except Exception as exc:  # noqa: BLE001
            logger.warning("[data_sync] 离线预编译索引重建跳过：%s", exc)
    return out
