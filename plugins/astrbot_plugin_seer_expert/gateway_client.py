# -*- coding: utf-8 -*-
"""seer-gateway 薄客户端（可选启用，网关离线时静默返回 None 供插件平滑回落直连）。"""
from __future__ import annotations

import logging
from typing import Any

import aiohttp

logger = logging.getLogger(__name__)


class SeerGatewayClient:
    def __init__(
        self,
        base_url: str,
        *,
        token: str = "",
        timeout_sec: float = 25.0,
    ) -> None:
        self.base_url = str(base_url or "").strip().rstrip("/")
        self.token = str(token or "").strip()
        self.timeout_sec = max(1.0, float(timeout_sec))

    @property
    def enabled(self) -> bool:
        return bool(self.base_url)

    def _headers(self) -> dict[str, str]:
        return {"X-Seer-Token": self.token} if self.token else {}

    async def _get_json(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any] | None:
        if not self.enabled:
            return None
        url = f"{self.base_url}{path}"
        timeout = aiohttp.ClientTimeout(total=self.timeout_sec)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as sess:
                async with sess.get(url, params=params, headers=self._headers()) as resp:
                    if resp.status != 200:
                        logger.warning("[gateway_client] %s returned HTTP %d", path, resp.status)
                        return None
                    payload = await resp.json()
                    if isinstance(payload, dict) and payload.get("ok"):
                        return payload
                    return None
        except Exception as exc:  # noqa: BLE001
            logger.debug("[gateway_client] %s 不可达，将回落直连：%s", path, exc)
            return None

    async def health(self) -> dict[str, Any] | None:
        return await self._get_json("/health")

    async def get_caliber(self) -> dict[str, Any] | None:
        return await self._get_json("/v1/caliber")

    async def query_pvp(self, account: int) -> dict[str, Any] | None:
        res = await self._get_json("/v1/pvp", {"account": str(int(account))})
        return res.get("data") if isinstance(res, dict) else None

    async def query_roster(self, account: int) -> dict[str, Any] | None:
        res = await self._get_json("/v1/roster", {"account": str(int(account))})
        return res.get("data") if isinstance(res, dict) else None

    async def query_online(self, account: int) -> dict[str, Any] | None:
        res = await self._get_json("/v1/online", {"account": str(int(account))})
        return res.get("data") if isinstance(res, dict) else None

    async def query_showcase(self, mmid: int) -> dict[str, Any] | None:
        res = await self._get_json("/v1/showcase", {"mmid": str(int(mmid))})
        return res.get("data") if isinstance(res, dict) else None

    async def query_vote(self, pool: str = "") -> dict[str, Any] | None:
        params = {"pool": pool} if pool else None
        res = await self._get_json("/v1/vote", params)
        return res.get("data") if isinstance(res, dict) else None
