"""精灵外号（别名）查询。

数据合并两处来源：
  1. 插件自带的别名库（`aliases.sqlite` 的 `pet_aliases` 表，含配置里的自定义外号）；
  2. 兄弟插件 `astrbot_plugin_seer_expert/kb.sqlite` 的 `pet_alias` 表（群聊 `/记外号` 登记的俗称，只读合并）。
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent
from sqlmodel import select

from ..data import PetAliasORM, PetDataGetter, db_manager


def _expert_kb_path() -> Path | None:
    """尝试定位 seer_expert 的 kb.sqlite（找不到返回 None，不强耦合）。"""
    cands: list[Path] = []
    env_dir = os.environ.get("SEER_EXPERT_DATA_DIR", "").strip()
    if env_dir:
        cands.append(Path(env_dir) / "kb.sqlite")
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_data_path

        cands.append(
            Path(get_astrbot_data_path())
            / "plugin_data"
            / "astrbot_plugin_seer_expert"
            / "kb.sqlite"
        )
    except Exception:
        pass
    env_inst = os.environ.get("ASTRBOT_INSTANCE", "").strip()
    if env_inst:
        cands.append(
            Path(env_inst)
            / "core"
            / "data"
            / "plugin_data"
            / "astrbot_plugin_seer_expert"
            / "kb.sqlite"
        )
    for p in cands:
        try:
            if p.is_file():
                return p
        except OSError:
            continue
    return None


def _kb_aliases_for_pet(pet_id: int) -> list[str]:
    kb_path = _expert_kb_path()
    if kb_path is None:
        return []
    try:
        con = sqlite3.connect(f"file:{kb_path}?mode=ro", uri=True, timeout=2)
    except sqlite3.Error:
        return []
    try:
        rows = con.execute(
            "select alias from pet_alias where pet_id=?", (int(pet_id),)
        ).fetchall()
        return [str(r[0]).strip() for r in rows if r and str(r[0]).strip()]
    except sqlite3.Error:
        return []
    finally:
        con.close()


def _kb_alias_all() -> list[tuple[str, int]]:
    kb_path = _expert_kb_path()
    if kb_path is None:
        return []
    try:
        con = sqlite3.connect(f"file:{kb_path}?mode=ro", uri=True, timeout=2)
    except sqlite3.Error:
        return []
    try:
        rows = con.execute("select alias, pet_id from pet_alias").fetchall()
        return [(str(r[0]).strip(), int(r[1])) for r in rows if r and str(r[0]).strip() and r[1]]
    except sqlite3.Error:
        return []
    finally:
        con.close()


class AliasHandler:
    async def query(self, event: AstrMessageEvent, arg: str = ""):
        if not db_manager.is_database_loaded("seerapi"):
            yield event.plain_result("❌数据库未加载，请稍后再试")
            return
        sessions = db_manager.get_all_sessions()
        name = (arg or "").strip()
        if not name:
            yield event.plain_result(self._summary(sessions))
            return

        pets = PetDataGetter(sessions, name)
        if not pets:
            yield event.plain_result(f"❌未找到匹配的精灵: {name}")
            return
        if len(pets) > 1:
            lines = [f"匹配到 {len(pets)} 只精灵，用 ID 再查一次："]
            lines.extend(f"{pet.id}. {pet.name}" for pet in pets[:20])
            yield event.plain_result("\n".join(lines))
            return

        pet = pets[0]
        aliases = self._aliases(sessions, int(pet.id))
        if not aliases:
            yield event.plain_result(f"【{pet.name}（{pet.id}）】没有收录外号。")
            return
        yield event.plain_result(
            f"🏷️【{pet.name}（{pet.id}）】的外号（{len(aliases)} 个）：\n"
            + "、".join(aliases)
        )

    @staticmethod
    def _aliases(sessions, pet_id: int) -> list[str]:
        found: set[str] = set()
        session = sessions.get("aliases")
        if session is not None:
            try:
                rows = session.exec(
                    select(PetAliasORM.name).where(PetAliasORM.target_id == pet_id)
                ).all()
                found.update(str(row).strip() for row in rows if str(row).strip())
            except Exception as e:
                logger.warning(f"外号查询失败: {e}")
        found.update(_kb_aliases_for_pet(pet_id))
        return sorted(found)

    def _summary(self, sessions) -> str:
        session = sessions.get("aliases")
        if session is None:
            return "❌别名库未加载，请稍后再试"
        try:
            rows = session.exec(select(PetAliasORM)).all()
        except Exception as e:
            logger.warning(f"别名库统计失败: {e}")
            return "❌别名库读取失败"
        kb_rows = _kb_alias_all()
        if not rows and not kb_rows:
            return "🏷️ 别名库是空的。发「外号 <精灵名>」也查不到东西。"
        pairs = {(str(r.name).strip(), int(r.target_id)) for r in rows if str(r.name).strip()}
        pairs.update(kb_rows)
        targets = {tid for _, tid in pairs}
        extra = f"（含群聊自记 {len(kb_rows)} 条）" if kb_rows else ""
        return (
            f"🏷️ 别名库共 {len(pairs)} 条外号{extra}，覆盖 {len(targets)} 只精灵。\n"
            "发「外号 <精灵名或ID>」看具体某只；登记新外号用 `/记外号 外号 精灵名`。"
        )
