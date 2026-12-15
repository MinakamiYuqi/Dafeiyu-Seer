# -*- coding: utf-8 -*-
"""赛尔号游戏内 TCP 协议独立本地网关（seer-gateway）。

目标：
  1. 集中托管服务小号长连接/串行排队/最小请求间隔限流，避免插件、监控、CLI 互相顶号；
  2. 提供唯一统计口径接口 `/v1/caliber`（直接引用 arena_caliber.py）；
  3. 仅监听 `127.0.0.1`，支持可选 `X-Seer-Token` 本机鉴权；
  4. 零额外重依赖（基于 AstrBot 环境内置的 aiohttp.web）。

用法：
    $env:SEER_ACCOUNT = "123456789"
    $env:SEER_PASSWORD = "..."
    python tools/seer_gateway.py --port 18461
"""
from __future__ import annotations

import argparse
import asyncio
import dataclasses
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any, Callable

from aiohttp import web

WORKSPACE = Path(__file__).resolve().parent.parent
_EXPERT_CANDS = (
    WORKSPACE / "plugins" / "astrbot_plugin_seer_expert",
    WORKSPACE / "astrbot_plugin_seer_expert",
)
EXPERT_DIR = next((p for p in _EXPERT_CANDS if p.is_dir()), _EXPERT_CANDS[0])
if str(EXPERT_DIR) not in sys.path:
    sys.path.insert(0, str(EXPERT_DIR))

logger = logging.getLogger("seer_gateway")


def _serialize(obj: Any) -> Any:
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return dataclasses.asdict(obj)
    return obj


class _TTLCache:
    def __init__(self) -> None:
        self._store: dict[str, tuple[float, Any]] = {}
        self.hits = 0
        self.misses = 0

    def get(self, key: str, ttl: float) -> tuple[bool, Any]:
        entry = self._store.get(key)
        if entry is not None and (time.monotonic() - entry[0]) < ttl:
            self.hits += 1
            return True, entry[1]
        self.misses += 1
        return False, None

    def set(self, key: str, value: Any) -> None:
        self._store[key] = (time.monotonic(), value)
        if len(self._store) > 512:
            # 淘汰最老的 64 条
            oldest = sorted(self._store.items(), key=lambda kv: kv[1][0])[:64]
            for k, _ in oldest:
                self._store.pop(k, None)


class GatewayCore:
    """网关核心：串行 IO 锁 + 限流间隔 + 分端点 TTL 缓存 + 可插拔协议提供器。"""

    def __init__(
        self,
        *,
        account: str = "",
        password: str = "",
        token: str = "",
        min_interval_sec: float = 0.5,
        providers: dict[str, Callable[..., Any]] | None = None,
    ) -> None:
        self.account = account or os.environ.get("SEER_ACCOUNT", "").strip()
        self.password = password or os.environ.get("SEER_PASSWORD", "").strip()
        self.token = token or os.environ.get("SEER_GATEWAY_TOKEN", "").strip()
        self.min_interval_sec = max(0.0, float(min_interval_sec))
        self._providers = dict(providers or {})
        self._io_lock = asyncio.Lock()
        self._last_io_at = 0.0
        self._cache = _TTLCache()
        self._started_at = time.time()
        self._requests = 0
        self._inflight_peak = 0
        self._inflight = 0

    def _check_auth(self, req: web.Request) -> bool:
        if not self.token:
            return True
        return req.headers.get("X-Seer-Token", "") == self.token

    async def _call_serialized(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        self._inflight += 1
        if self._inflight > self._inflight_peak:
            self._inflight_peak = self._inflight
        try:
            async with self._io_lock:
                if self.min_interval_sec > 0 and self._last_io_at > 0:
                    wait = self.min_interval_sec - (time.monotonic() - self._last_io_at)
                    if wait > 0:
                        await asyncio.sleep(wait)
                res = fn(*args, **kwargs)
                if asyncio.iscoroutine(res):
                    res = await res
                self._last_io_at = time.monotonic()
                return res
        finally:
            self._inflight -= 1

    def _require_creds(self) -> tuple[str, str] | None:
        if self.account and self.password:
            return self.account, self.password
        return None

    async def _default_pvp(self, target: int) -> dict[str, Any]:
        creds = self._require_creds()
        if not creds:
            return {"error": "网关未配置服务账号（SEER_ACCOUNT / SEER_PASSWORD）"}
        import seer_pvp

        return await seer_pvp.query_pvp_async(target, creds[0], creds[1])

    async def _default_roster(self, target: int) -> dict[str, Any]:
        creds = self._require_creds()
        if not creds:
            return {"error": "网关未配置服务账号（SEER_ACCOUNT / SEER_PASSWORD）"}
        import seer_pvp

        return await seer_pvp.query_roster_async(target, creds[0], creds[1])

    async def _default_online(self, target: int) -> dict[str, Any]:
        creds = self._require_creds()
        if not creds:
            return {"error": "网关未配置服务账号（SEER_ACCOUNT / SEER_PASSWORD）"}
        import seer_online

        prof = await seer_online.query_online_async(target, creds[0], creds[1])
        return _serialize(prof)

    async def _default_showcase(self, target: int) -> dict[str, Any]:
        creds = self._require_creds()
        if not creds:
            return {"target": target, "count": 0, "pets": [], "error": "网关未配置服务账号"}
        import seer_showcase

        return await asyncio.to_thread(
            seer_showcase.query_showcase_sync, target, creds[0], creds[1]
        )

    async def _default_vote(self, pool: str) -> dict[str, Any]:
        creds = self._require_creds()
        if not creds:
            return {"error": "网关未配置服务账号"}
        import seer_vote

        p = pool.strip()
        if p in ("限2", "限制", "191"):
            return await asyncio.to_thread(
                seer_vote.probe_latest_sync, 191, account=creds[0], password=creds[1]
            )
        if p in ("限3", "准限制", "192"):
            return await asyncio.to_thread(
                seer_vote.probe_latest_sync, 192, account=creds[0], password=creds[1]
            )
        return await asyncio.to_thread(
            seer_vote.analyse_pools_sync, account=creds[0], password=creds[1]
        )

    def _get_provider(self, name: str) -> Callable[..., Any]:
        if name in self._providers:
            return self._providers[name]
        return getattr(self, f"_default_{name}")

    # ------------------------------------------------------------------
    # HTTP Handlers
    # ------------------------------------------------------------------
    async def handle_health(self, req: web.Request) -> web.Response:
        return web.json_response(
            {
                "ok": True,
                "service": "seer-gateway",
                "uptime_sec": round(time.time() - self._started_at, 1),
                "has_creds": bool(self.account and self.password),
                "requests": self._requests,
                "inflight": self._inflight,
                "inflight_peak": self._inflight_peak,
                "cache_hits": self._cache.hits,
                "cache_misses": self._cache.misses,
            }
        )

    async def handle_caliber(self, req: web.Request) -> web.Response:
        import arena_caliber

        return web.json_response(
            {
                "ok": True,
                "draw_weight": arena_caliber.DRAW_WEIGHT,
                "formula": "(wins + draws * draw_weight) / total",
                "grade_thresholds": {"SSS": 71, "SS": 62, "S": 40, "A": 25},
            }
        )

    async def _handle_mmid_query(
        self, req: web.Request, *, kind: str, param: str, ttl: float
    ) -> web.Response:
        if not self._check_auth(req):
            return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
        self._requests += 1
        raw = (req.query.get(param) or "").strip()
        if not raw.isdigit():
            return web.json_response({"ok": False, "error": f"invalid {param}"}, status=400)
        target = int(raw)
        if not 0 < target <= 0xFFFFFFFF:
            return web.json_response({"ok": False, "error": f"{param} out of range"}, status=400)

        bypass = req.query.get("nocache", "") in ("1", "true")
        ckey = f"{kind}:{target}"
        if not bypass:
            hit, val = self._cache.get(ckey, ttl)
            if hit:
                return web.json_response({"ok": True, "cached": True, "data": val})

        try:
            data = await self._call_serialized(self._get_provider(kind), target)
            data = _serialize(data)
        except Exception as exc:  # noqa: BLE001
            return web.json_response(
                {"ok": False, "error": f"{type(exc).__name__}: {exc}"}, status=502
            )

        if isinstance(data, dict) and not data.get("error"):
            self._cache.set(ckey, data)
        return web.json_response({"ok": True, "cached": False, "data": data})

    async def handle_pvp(self, req: web.Request) -> web.Response:
        return await self._handle_mmid_query(req, kind="pvp", param="account", ttl=120.0)

    async def handle_roster(self, req: web.Request) -> web.Response:
        return await self._handle_mmid_query(req, kind="roster", param="account", ttl=60.0)

    async def handle_online(self, req: web.Request) -> web.Response:
        return await self._handle_mmid_query(req, kind="online", param="account", ttl=30.0)

    async def handle_showcase(self, req: web.Request) -> web.Response:
        return await self._handle_mmid_query(req, kind="showcase", param="mmid", ttl=60.0)

    async def handle_vote(self, req: web.Request) -> web.Response:
        if not self._check_auth(req):
            return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
        self._requests += 1
        pool = (req.query.get("pool") or "").strip()
        ckey = f"vote:{pool or 'auto'}"
        hit, val = self._cache.get(ckey, 60.0)
        if hit:
            return web.json_response({"ok": True, "cached": True, "data": val})
        try:
            data = await self._call_serialized(self._get_provider("vote"), pool)
            data = _serialize(data)
        except Exception as exc:  # noqa: BLE001
            return web.json_response(
                {"ok": False, "error": f"{type(exc).__name__}: {exc}"}, status=502
            )
        if isinstance(data, dict) and not data.get("error"):
            self._cache.set(ckey, data)
        return web.json_response({"ok": True, "cached": False, "data": data})


def create_app(core: GatewayCore | None = None) -> web.Application:
    gw = core or GatewayCore()
    app = web.Application()
    app["gateway"] = gw
    app.router.add_get("/health", gw.handle_health)
    app.router.add_get("/v1/caliber", gw.handle_caliber)
    app.router.add_get("/v1/pvp", gw.handle_pvp)
    app.router.add_get("/v1/roster", gw.handle_roster)
    app.router.add_get("/v1/online", gw.handle_online)
    app.router.add_get("/v1/showcase", gw.handle_showcase)
    app.router.add_get("/v1/vote", gw.handle_vote)
    return app


def main() -> int:
    ap = argparse.ArgumentParser(description="赛尔号本地游戏协议网关（仅绑定本机回环）")
    ap.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    ap.add_argument("--port", type=int, default=18461, help="监听端口（默认 18461）")
    ap.add_argument("--token", default="", help="可选鉴权 token（也可通过 SEER_GATEWAY_TOKEN 设置）")
    ap.add_argument("--min-interval", type=float, default=0.5, help="两次协议请求最小间隔秒数")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    core = GatewayCore(token=args.token, min_interval_sec=args.min_interval)
    app = create_app(core)
    logger.info("seer-gateway listening on http://%s:%d (auth=%s)", args.host, args.port, bool(core.token))
    web.run_app(app, host=args.host, port=args.port, print=None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
