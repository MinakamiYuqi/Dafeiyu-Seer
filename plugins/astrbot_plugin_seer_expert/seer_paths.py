# -*- coding: utf-8 -*-
"""Single source of truth for filesystem paths across seer_expert modules.

Eliminates 8 divergent copies of `_seerapi_path()` / `icon_root` / `plugin_data`
resolution across main.py, db.py, seer_pvp.py, seer_redeem.py, seer_arena_view.py,
seer_vote.py, and _xm/*.py.
"""
from __future__ import annotations

import os
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent


def _astrbot_data_root() -> Path | None:
    """Return AstrBot's `core/data` directory when running inside an instance or env."""
    env_inst = os.environ.get("ASTRBOT_INSTANCE")
    if env_inst:
        cand = Path(env_inst) / "core" / "data"
        if cand.is_dir():
            return cand

    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_data_path
        p = Path(get_astrbot_data_path())
        if (p / "plugin_data").is_dir():
            return p
    except Exception:
        pass

    # When deployed at <instance>/core/data/plugins/astrbot_plugin_seer_expert
    for parent in PLUGIN_DIR.parents:
        if parent.name == "plugins" and (parent.parent / "plugin_data").is_dir():
            return parent.parent
    return None


def plugin_data_dir(plugin_name: str = "astrbot_plugin_seer_expert") -> Path:
    """Return writable plugin_data directory for a given plugin."""
    env_dir = os.environ.get("SEER_EXPERT_DATA_DIR")
    if env_dir and plugin_name == "astrbot_plugin_seer_expert":
        return Path(env_dir)

    root = _astrbot_data_root()
    if root is not None:
        return root / "plugin_data" / plugin_name

    # Workspace / CLI fallback
    return PLUGIN_DIR / "data"


def seer_info_data_dir() -> Path:
    return plugin_data_dir("astrbot_plugin_seer_info")


def find_seerapi_db(explicit: str | Path | None = None, kb_dir: str | Path | None = None) -> str:
    """Locate `seerapi.sqlite` using deterministic priority order."""
    cands: list[Path] = []
    if explicit:
        cands.append(Path(explicit))
    env_p = os.environ.get("SEERAPI_DB_PATH")
    if env_p:
        cands.append(Path(env_p))
    if kb_dir:
        kd = Path(kb_dir)
        cands.append(kd / "seerapi.sqlite")
        cands.append(kd.parent / "astrbot_plugin_seer_info" / "seerapi.sqlite")

    cands.append(seer_info_data_dir() / "seerapi.sqlite")
    cands.append(plugin_data_dir("astrbot_plugin_seer_expert") / "seerapi.sqlite")
    # Workspace data fallback
    cands.append(PLUGIN_DIR.parent / "data" / "seerapi.sqlite")
    cands.append(PLUGIN_DIR.parent / "astrbot_plugin_seer_info" / "seerapi.sqlite")

    for c in cands:
        try:
            if c.is_file():
                return str(c)
        except OSError:
            continue
    return str(cands[0]) if cands else ""


def find_aliases_db(seerapi_path: str | Path | None = None) -> str:
    """Locate `aliases.sqlite` adjacent to `seerapi.sqlite` or in plugin_data."""
    cands: list[Path] = []
    if seerapi_path:
        cands.append(Path(seerapi_path).parent / "aliases.sqlite")
    cands.append(seer_info_data_dir() / "aliases.sqlite")
    cands.append(PLUGIN_DIR.parent / "data" / "aliases.sqlite")
    for c in cands:
        try:
            if c.is_file():
                return str(c)
        except OSError:
            continue
    return str(cands[0]) if cands else ""


def find_icon_root(seerapi_path: str | Path | None = None) -> str:
    """Locate `icon_assets` directory."""
    cands: list[Path] = []
    if seerapi_path:
        cands.append(Path(seerapi_path).parent / "icon_assets")
    cands.append(seer_info_data_dir() / "icon_assets")
    cands.append(plugin_data_dir("astrbot_plugin_seer_expert") / "icon_assets")
    for c in cands:
        try:
            if c.is_dir():
                return str(c)
        except OSError:
            continue
    return ""


def roster_cache_dir(data_dir: str | Path | None = None) -> str:
    """Always store generated roster PNGs in plugin_data (never pollute plugin source)."""
    base = Path(data_dir) if data_dir else plugin_data_dir("astrbot_plugin_seer_expert")
    d = base / "cache" / "roster"
    d.mkdir(parents=True, exist_ok=True)
    return str(d)


def find_pet_configs_dir(seerapi_path: str | Path | None = None) -> str:
    """Locate `astrbot_plugin_seer_info/pet_configs` directory for player-uploaded configs."""
    cands: list[Path] = []
    if seerapi_path:
        cands.append(Path(seerapi_path).parent / "pet_configs")
    cands.append(seer_info_data_dir() / "pet_configs")
    for c in cands:
        try:
            if c.is_dir():
                return str(c)
        except OSError:
            continue
    return ""
