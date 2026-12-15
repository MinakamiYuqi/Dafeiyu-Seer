# -*- coding: utf-8 -*-
"""Unified proxy detection and aiohttp session factory for seer_expert sync modules."""
from __future__ import annotations

import asyncio
import os
import socket
from typing import Iterable

import aiohttp

DEFAULT_PROXY_PORTS: tuple[int, ...] = (7890, 7891, 10809)


def probe_proxy_sync(
    env_var: str = "SEER_SYNC_PROXY",
    ports: Iterable[int] = DEFAULT_PROXY_PORTS,
    timeout: float = 0.2,
) -> str:
    """Return local HTTP proxy URL if reachable, or '' for direct connection.

    Environment variable ``env_var`` overrides auto-detection:
      - unset: probe localhost ports in order
      - 'http://...': force that proxy
      - '' (empty string): force direct connection
    """
    override = os.environ.get(env_var)
    if override is not None:
        return override.strip()
    for port in ports:
        try:
            with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout):
                return f"http://127.0.0.1:{int(port)}"
        except OSError:
            continue
    return ""


async def probe_proxy_async(
    env_var: str = "SEER_SYNC_PROXY",
    ports: Iterable[int] = DEFAULT_PROXY_PORTS,
    timeout: float = 0.2,
) -> str:
    """Non-blocking proxy probe for async sync loops."""
    override = os.environ.get(env_var)
    if override is not None:
        return override.strip()
    for port in ports:
        try:
            _, writer = await asyncio.wait_for(
                asyncio.open_connection("127.0.0.1", int(port)),
                timeout=timeout,
            )
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            return f"http://127.0.0.1:{int(port)}"
        except (OSError, asyncio.TimeoutError):
            continue
    return ""


def make_session(
    headers: dict[str, str] | None = None,
    proxy: str = "",
    ssl_verify: bool = True,
) -> aiohttp.ClientSession:
    """Create an aiohttp.ClientSession with optional proxy and explicit TLS control."""
    kwargs: dict = {}
    if headers:
        kwargs["headers"] = headers
    if proxy:
        kwargs["proxy"] = proxy
    if not ssl_verify:
        kwargs["connector"] = aiohttp.TCPConnector(ssl=False)
    return aiohttp.ClientSession(**kwargs)
