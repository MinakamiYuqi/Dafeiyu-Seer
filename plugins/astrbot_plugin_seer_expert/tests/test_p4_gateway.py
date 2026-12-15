# -*- coding: utf-8 -*-
"""P4 独立本地协议网关（tools/seer_gateway.py）与薄客户端（gateway_client.py）端到端集成测试。"""
from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path

from aiohttp import web

from gateway_client import SeerGatewayClient


def _load_gateway_module():
    here = Path(__file__).resolve()
    cands = [
        here.parents[2] / "tools" / "seer_gateway.py",
        here.parents[3] / "scripts" / "seer_gateway.py",
        here.parents[2] / "scripts" / "seer_gateway.py",
    ]
    gw_path = next((p for p in cands if p.is_file()), cands[0])
    spec = importlib.util.spec_from_file_location("seer_gateway_mod", gw_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_gateway_end_to_end_cache_auth_serialization_and_fallback():
    gw_mod = _load_gateway_module()

    async def _run():
        calls = {"pvp": 0, "showcase": 0, "online": 0, "vote": 0}
        concurrent_active = 0
        concurrent_peak = 0

        async def fake_pvp(target: int):
            nonlocal concurrent_active, concurrent_peak
            calls["pvp"] += 1
            concurrent_active += 1
            concurrent_peak = max(concurrent_peak, concurrent_active)
            await asyncio.sleep(0.03)
            concurrent_active -= 1
            return {"target": target, "pvp": {"jingji": {"win": 10, "total": 15}}, "error": None}

        async def fake_showcase(target: int):
            calls["showcase"] += 1
            return {"target": target, "count": 1, "pets": [{"pet_id": 3432}], "error": None}

        async def fake_online(target: int):
            calls["online"] += 1
            return {"user_id": target, "online": True, "server_id": 8, "nick": "测试号"}

        async def fake_vote(pool: str):
            calls["vote"] += 1
            return {"active": 192, "pool": pool or "auto", "rows": []}

        core = gw_mod.GatewayCore(
            token="secret-local-token",
            min_interval_sec=0.01,
            providers={
                "pvp": fake_pvp,
                "showcase": fake_showcase,
                "online": fake_online,
                "vote": fake_vote,
            },
        )
        app = gw_mod.create_app(core)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        base_url = f"http://127.0.0.1:{port}"

        try:
            # 1. 无 token 被拒 (401 -> 客户端安全返回 None)
            bad_client = SeerGatewayClient(base_url, token="wrong")
            assert await bad_client.query_pvp(123456) is None

            # 2. 正常鉴权客户端
            cli = SeerGatewayClient(base_url, token="secret-local-token")
            cal = await cli.get_caliber()
            assert cal is not None and cal["draw_weight"] == 0.25

            # 3. 并发请求 3 个不同米米号，验证服务端串行锁保证 concurrent_peak == 1
            res_list = await asyncio.gather(
                cli.query_pvp(10001),
                cli.query_pvp(10002),
                cli.query_pvp(10003),
            )
            assert all(r and r["pvp"]["jingji"]["win"] == 10 for r in res_list)
            assert concurrent_peak == 1
            assert calls["pvp"] == 3

            # 4. TTL 缓存命中：再查 10001 不重复调用 provider
            r_cached = await cli.query_pvp(10001)
            assert r_cached and r_cached["target"] == 10001
            assert calls["pvp"] == 3

            # 5. showcase / online / vote 端点畅通
            sc = await cli.query_showcase(10001)
            assert sc and sc["count"] == 1
            on = await cli.query_online(10001)
            assert on and on["online"] is True and on["nick"] == "测试号"
            vt = await cli.query_vote("限3")
            assert vt and vt["active"] == 192

            # 6. health 端点统计完整
            h = await cli.health()
            assert h and h["ok"] is True and h["cache_hits"] >= 1
        finally:
            await runner.cleanup()

        # 7. 网关停机后客户端平滑返回 None（绝不抛异常阻断直连降级）
        dead_cli = SeerGatewayClient(base_url, token="secret-local-token", timeout_sec=1.5)
        assert await dead_cli.query_pvp(10001) is None

    asyncio.run(_run())
