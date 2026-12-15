"""赛尔知识库插件：把 SeerAPI 本地库变成可调用的工具，查不到就让人补。"""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import re
import shutil
import threading
import time
from datetime import datetime

from astrbot.api import AstrBotConfig, llm_tool, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star
from astrbot.core.message.components import Image as ImageComp
from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path

from .db import SeerKnowledge
# ★ 2026-11-25：data_sync / manual_sync / render_card 都**不在顶层导入**了 ——
#   它们合计 ~2.4 秒（实测 render_card 801ms、data_sync 505ms，首次还会更贵），
#   全压在 AstrBot 启动路径上纯属浪费：同步是后台任务、出图是用户点了才跑。
#   改成「用到时再 import」（惰性），启动立刻省 2 秒左右。
from .focus import clear_focus, is_active as focus_is_active, set_focus
from .formula import estimate, explain, explain_settle, settle, combo_damage, explain_combo
from .arena_caliber import eff_rate

from .prompts.seer_rules import build_local_source_texts
from .prompts.session_state import TopicStateManager, classify_intent
from .prompts.tool_gate import apply_tool_gate
from .services.config_service import (
    apply_config_tweak,
    format_config_card_reply,
    format_config_tweak_reply,
    prepare_config_card,
    solve_ev_targets,
)
from .services.damage_service import format_damage_report, parse_span_spec as _parse_span_spec
from .services.dev_tools_service import (
    CODE_EXTS as _DEV_CODE_EXTS,
    CODE_ROOTS as _DEV_CODE_ROOTS,
    find_callers as _svc_find_callers,
    read_code_file as _svc_read_code_file,
    resolve_code_path as _svc_resolve_code_path,
    write_dev_reply_file as _svc_write_dev_reply,
)
from .services.moveset_service import build_moveset_report
from .services.pet_query_service import (
    format_equip_compare,
    format_equip_report,
    format_mintmark_report,
)
from .services.tier_service import TIER_BY_ORDINAL, parse_tier_spec

PLUGIN_NAME = "astrbot_plugin_seer_expert"




class SeerExpertPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig | dict | None = None):
        super().__init__(context)
        # ★ 2026-11-25：启动耗时打点。鱼片说「最近重启有点慢」，
        #   日志里插件加载完到"代理守护已启动"之间有 11 秒无输出，
        #   分不清是 SeerKnowledge 连接慢（61MB seerapi）、render_card 导入慢、
        #   还是 create_task 首次调度慢。先打点，下一次重启就能直接读出来，别再猜。
        _t0 = time.time()
        self.cfg = config or {}
        data_root = get_astrbot_plugin_data_path()
        self.data_dir = os.path.join(data_root, PLUGIN_NAME)
        os.makedirs(self.data_dir, exist_ok=True)
        try:
            from .seer_paths import find_seerapi_db
            seer_path = find_seerapi_db(
                explicit=str(self._c("seer_db_path", "") or "") or None,
                kb_dir=self.data_dir,
            )
        except Exception:
            here = os.path.dirname(os.path.abspath(__file__))
            candidates = [
                str(self._c("seer_db_path", "") or ""),
                os.path.join(data_root, "astrbot_plugin_seer_info", "seerapi.sqlite"),
                os.path.join(self.data_dir, "..", "astrbot_plugin_seer_info", "seerapi.sqlite"),
                os.path.join(here, "..", "..", "plugin_data", "astrbot_plugin_seer_info", "seerapi.sqlite"),
            ]
            seer_path = next(
                (c for c in candidates if c and os.path.isfile(os.path.abspath(c))),
                candidates[1],
            )
        self._bg_tasks: set = set()
        # 配置图缓存：内存热缓存 + kb.sqlite.session_kv 持久化（重启不丢）
        self._config_cache: dict[str, dict] = {}
        # 赛尔话题会话粘性状态机（解决追问失忆 + 跨轮去重 + 意图分流）
        try:
            _sticky_ttl = float(self._c("topic_sticky_seconds", 300) or 300)
        except (TypeError, ValueError):
            _sticky_ttl = 300.0
        self._topic_state = TopicStateManager(ttl_seconds=_sticky_ttl)
        self.kb = SeerKnowledge(str(seer_path), os.path.join(self.data_dir, "kb.sqlite"))
        _t_kb = time.time()
        self._data_root = data_root

        # ★ 2026-11-16：把「真实存在」的 icon_assets 告诉 render_card。
        #   不能用 get_astrbot_plugin_data_path() 拼 —— 实测在 cwd=实例根 时
        #   它返回 实例/data/plugin_data（真实是 实例/core/data/plugin_data）。
        #   seer_path 是能读到 seerapi.sqlite 的绝对路径，同目录就是 icon_assets。
        # ★ 2026-11-25：图标目录改**惰性设置**（见 _ensure_icon_root）。
        #   原先这里 `from .render_card import set_icon_root` —— 一 import 就把整个
        #   render_card 拉进来（实测 1.9 秒），而它只在「出配置图」时才用得到。
        #   移到首次出图前，启动直接省下这 1.9 秒。
        self._icon_root_ready = False

        # ★ 2026-11-16：启动时打一行代码版本，省得以后反复怀疑「到底重启没有」。
        #   改完代码 → 同步实例 → 重启，这一行的 mtime 必须变；
        #   不变就是没重启（或者同步到了别的目录）。
        try:
            import time as _t

            _here = os.path.dirname(os.path.abspath(__file__))
            _stamps = []
            for _f in ("db.py", "main.py", "render_card.py"):
                _p = os.path.join(_here, _f)
                if os.path.isfile(_p):
                    _stamps.append(f"{_f} {_t.strftime('%m-%d %H:%M', _t.localtime(os.path.getmtime(_p)))}")
            logger.info("[赛尔] 代码版本 → %s", " ｜ ".join(_stamps))
        except Exception:  # noqa: BLE001
            pass
        if not self.kb.available():
            logger.warning(f"[赛尔知识库] 没找到 SeerAPI 本地库：{seer_path}")
        else:
            logger.info(f"[赛尔知识库] 使用数据库：{seer_path}")
        # Clash / NapCat 进程守护已抽离至独立脚本 tools/bot_ops_guardian.py，不再阻塞插件事件循环
        # 游戏内实时查询（seer_pvp / seer_roster）
        # 服务账号同一时刻只能一个在线，两次查询撞一起会互相踢下线 —— 必须串行
        self._seer_io_lock = asyncio.Lock()
        # 米米号 → (时间戳, 结果)；60 秒内重复查询直接复用，少登一次是一次
        self._seer_cache: dict[str, tuple[float, dict]] = {}
        self._SEER_CACHE_TTL = 60.0
        # 手册库定时同步（manual_db 原先只由 bot 命令触发，没人发命令就永远不更新）
        try:
            self._manual_sync_task = asyncio.create_task(self._manual_sync_loop())
            self._data_sync_task = asyncio.create_task(self._data_sync_loop())
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[手册同步] 定时任务启动失败: {exc}")
        logger.info(
            f"[赛尔启动] 插件初始化 {(time.time() - _t0) * 1000:.0f} ms"
            f"（知识库连接 {( _t_kb - _t0) * 1000:.0f} ms，其余为 import/建目录/后台任务）"
        )

    def _ensure_icon_root(self) -> None:
        """首次出配置图前才导入 render_card 并设置图标目录。

        ★ 2026-11-25：从 __init__ 挪出来。`from .render_card import set_icon_root`
          实测要 1.9 秒（它连带 import PIL/字体/绘制一堆），而启动阶段根本不用出图。
          只做一次（_icon_root_ready 记号），失败也不影响出图（只是没有本地图标缓存）。
        """
        if getattr(self, "_icon_root_ready", False):
            return
        self._icon_root_ready = True
        try:
            from .render_card import set_icon_root

            _root = os.path.join(os.path.dirname(os.path.abspath(self.kb.seer_path)),
                                 "icon_assets")
            if os.path.isdir(_root):
                set_icon_root(_root)
                logger.info(f"[赛尔配置图] 图标目录：{_root}")
            else:
                logger.warning(f"[赛尔配置图] 图标目录不存在，本地缓存不生效：{_root}")
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[赛尔配置图] 注入图标目录失败：{exc}")

    # ---------------- 手册库定时同步 ----------------
    # 背景（2026-11-06）：manual_db 由 manual_sync.sync() 从「火の辞典」拉取，
    # 但原先唯一触发点是 bot 命令 cmd_sync_manual —— 没人发命令就永远不动。
    # 实测停在 11-03，而上游 11-05 的包里已经有「神魂之器」「神途之熠」，
    # 导致 seer_glossary 一连几天查不到新词条。
    # 这里补一个后台循环：启动后等 10 分钟跑第一轮（别跟启动抢资源），之后每 N 小时一轮。
    _MANUAL_SYNC_FIRST_DELAY = 600.0

    async def _manual_sync_loop(self):
        if not bool(self._c("manual_sync_enabled", True)):
            logger.info("[手册同步] 已禁用（manual_sync_enabled=false）")
            return
        try:
            hours = float(self._c("manual_sync_hours", 24) or 24)
        except (TypeError, ValueError):
            hours = 24.0
        interval = max(hours, 0.5) * 3600.0
        await asyncio.sleep(self._MANUAL_SYNC_FIRST_DELAY)
        while True:
            try:
                db_dir = os.path.join(self.data_dir, "manual_db")
                from .manual_sync import sync as sync_manual   # 惰性导入，别压启动
                res = await sync_manual(db_dir)
                bad = [
                    f"{k}={v}" for k, v in res.items()
                    if any(x in v for x in ("失败", "丢弃", "HTTP"))
                ]
                if bad:
                    logger.warning(
                        f"[手册同步] {len(res) - len(bad)}/{len(res)} 成功，失败：{'｜'.join(bad)}"
                    )
                else:
                    logger.info(f"[手册同步] 完成 {len(res)}/{len(res)} 个库")
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                # 断网/上游挂了都是正常路径，打一条警告等下一轮，不要打死循环
                logger.warning(f"[手册同步] 本轮失败：{type(exc).__name__}: {exc}")
            await asyncio.sleep(interval)


    # ---------------- seerapi / aliases 定时同步 ----------------
    # 这两个库以前由第三方插件 astrbot_plugin_seer_info 维护，现在自己管，
    # 不再依赖它。上游地址和验货规则见 data_sync.py 头部注释。
    _DATA_SYNC_FIRST_DELAY = 180.0

    async def _data_sync_loop(self):
        """每 60 分钟比对一次上游 .sha256，有变化才下载。

        验货闸门不通过时整包丢弃、保留旧库 —— 上游曾漏发 34 张表
        （含 pet_special_effect），无校验直接覆盖会让专属名词查询静默失效。
        """
        await asyncio.sleep(self._DATA_SYNC_FIRST_DELAY)
        while True:
            try:
                # 下到「实际被读取的那个目录」。seerapi 可能在
                # plugin_data/astrbot_plugin_seer_info/ 下（见 __init__ 的 candidates），
                # 用 self.data_dir 会下到 expert 目录，下完也没人读。
                seer_dir = os.path.dirname(os.path.abspath(self.kb.seer_path))
                from .data_sync import sync_all as sync_data   # 惰性导入，别压启动
                res = await sync_data(seer_dir)
                for k, v in res.items():
                    if any(x in v for x in ("failed", "失", "未通过", "丢弃", "跳过")):
                        logger.warning("[data_sync] %s -> %s", k, v)
                    else:
                        logger.info("[data_sync] %s -> %s", k, v)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("[data_sync] round failed: %s: %s", type(exc).__name__, exc)
            await asyncio.sleep(60 * 60)
    # ---------------- 出站消息清洗：去掉模型漏出来的“代码样”标记 ----------------
    @staticmethod
    def _clean_outgoing(text: str) -> str:
        """出站文本清洗：把一切“代码样”残留清掉。

        meme_manager 的标记 &&分类&& 由它自己在更早阶段消费（换成图片并删掉标记），
        走到这里的标记说明没被消费，留着只会变成一串字符，所以一律删除。
        """
        if not text:
            return text
        import re as _re

        out = text
        out = _re.sub(r"&&[^&\r\n]{1,64}&&", "", out)      # &&sleep&&
        out = _re.sub(r"[&]{1,2}[A-Za-z_]{2,20}[&]{1,2}", "", out)  # &sleep& / &&x&
        out = _re.sub(r"\[CQ:[^\]]*\]", "", out)
        out = _re.sub(r"\[ComponentType\.[A-Za-z_]+\]", "", out)
        out = _re.sub(r"\[Component\.[A-Za-z_]+\]", "", out)
        out = _re.sub(r"<\|?[a-zA-Z_]{2,20}\|?>", "", out)
        out = _re.sub(r"[ \t]+\n", "\n", out)
        out = _re.sub(r"\n{3,}", "\n\n", out)
        out = _re.sub(r" {2,}", " ", out)
        return out.strip()


    @filter.on_decorating_result()
    async def clean_outgoing_markers(self, event: AstrMessageEvent):
        """发送前清洗文本，避免群友看到 &sleep& / CQ 码这种东西。"""
        try:
            result = event.get_result()
            if result is None or not getattr(result, "chain", None):
                return
            changed = False
            for comp in result.chain:
                text = getattr(comp, "text", None)
                if isinstance(text, str) and text:
                    new = self._clean_outgoing(text)
                    if new != text:
                        comp.text = new if new else "\u200b"
                        changed = True
            if changed:
                logger.info("[出站清洗] 已移除残留标记（&sleep& / CQ 码 / 组件标签）")
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[出站清洗] 跳过: {exc}")

    # （原 Clash Party 代理守护 / NapCat 自动登录与平台守护 408 行已抽离到 tools/bot_ops_guardian.py）

    def _db_missing(self) -> str:
        """本地库读不到时给一句明确的话，避免模型说成“连不上数据库”。"""
        if self.kb.available():
            return ""
        return (
            "本地 SeerAPI 库当前读不到（文件被占用、正在被覆盖或路径变更）。"
            "这不是网络问题，稍后再试；如果持续出现，请让管理员检查插件数据目录。"
        )

    def _c(self, key: str, default):
        value = self.cfg.get(key, default) if hasattr(self.cfg, "get") else default
        return default if value is None else value

    # ---------------- 专注模式 ----------------

    def _umo(self, event: AstrMessageEvent) -> str:
        return str(getattr(event, "unified_msg_origin", "") or "")

    def _focus_active(self, event: AstrMessageEvent) -> bool:
        return focus_is_active(self._data_root, self._umo(event))

    def _strip_patterns(self) -> list[str]:
        raw = str(self._c("focus_strip_patterns", "") or "")
        return [x.strip() for x in raw.splitlines() if x.strip()]

    SEER_HINTS = ("赛尔", "精灵", "魂印", "技能", "刻印", "宝石", "套装", "部件", "称号",
                  "属性", "克制", "配招", "伤害", "第五", "巅峰", "进化", "皮肤",
                  "表哥", "表姐", "帝皇之戎", "帝皇之御", "帝皇之钺", "空元", "失力", "抗性",
                  "暴击", "减伤", "增伤", "粉伤", "真伤", "固伤", "红伤", "时点", "先手")

    def _looks_seer(self, text: str) -> bool:
        t = text or ""
        return any(h in t for h in self.SEER_HINTS)

    @filter.on_llm_response()
    async def record_bot_reply(self, event: AstrMessageEvent, response=None) -> None:
        """把 bot 自己的回复记一份 —— 只记私聊，配置开关默认关。

        ★ 2026-11-18 加。之前三条路都拿不到 bot 说的话：
          ① astrbot.log 不含 LLM 输出
          ② traces.db 只有 span（plugin_handler / tool / message），没有文本
          ③ conversations 表是 LLM 上下文快照，本机 11-17 16:19 就停更了
        于是维护方想问「bot 到底回了什么」只能靠猜，今晚就吃过这个亏
        （它报「⑤ 还是漏」，实际是旧上下文残留，但它自己的原话没人看得到）。

        群里不记：量大、涉及别人；只记 FriendMessage。
        写 plugin_data/_bot_chat.md，用 `_re/q.py chat` 读。
        """
        if not self._c("dev_chat_log", False):
            return
        try:
            umo = str(getattr(event, "unified_msg_origin", "") or "")
            if "FriendMessage" not in umo:
                return
            chain = getattr(response, "result_chain", None)
            text = str((chain.get_plain_text() if chain is not None else "") or "").strip()
            if not text:
                return
            asked = str(getattr(event, "message_str", "") or "")[:300].strip()
            stamp = datetime.now().strftime("%m-%d %H:%M")
            block = f"\n## {stamp}\n\n**你**：{asked}\n\n**bot**：{text[:4000]}\n"
            path = os.path.join(self.data_dir, "_bot_chat.md")
            # ★ 2026-11-23（十四号鱼）：**加滚动**。原来是纯 append，开关一开就会
            #   无限长（单条上限 4000 字，一天十几条就是几十 KB，一年几 MB）。
            #   留最近 200 块 ≈ 一周私聊量，够排查，也不会把磁盘吃掉。
            old_chat = ""
            if os.path.isfile(path):
                with open(path, encoding="utf-8", errors="replace") as fh:
                    old_chat = fh.read()
            _chunks = old_chat.split("\n## ") if old_chat else []
            _keep = _chunks[-199:] if len(_chunks) > 200 else _chunks
            _head = "\n## ".join(_keep)
            with open(path, "w", encoding="utf-8") as fh:
                if _head:
                    fh.write(_head)
                fh.write(block)

            # ★ 2026-11-18：思考链单独记（默认关）。AstrBot 不把 reasoning 写日志，
            #   但 LLMResponse.reasoning_content 里就有，钩子能直接读。
            think = str(getattr(response, "reasoning_content", "") or "").strip()
            if think and self._c("dev_think_log", False):
                tpath = os.path.join(self.data_dir, "_bot_think.md")
                old_txt = ""
                if os.path.isfile(tpath):
                    with open(tpath, encoding="utf-8", errors="replace") as fh:
                        old_txt = fh.read()
                # 滚动：只留最近 60 块，防止文件无限长大
                chunks = old_txt.split("\n## ") if old_txt else []
                keep = chunks[-59:] if len(chunks) > 60 else chunks
                head = "\n## ".join(keep)
                with open(tpath, "w", encoding="utf-8") as fh:
                    if head:
                        fh.write(head)
                    fh.write(f"\n## {stamp}\n\n**问**：{asked}\n\n{think[:6000]}\n")
        except Exception:  # noqa: BLE001
            logger.debug("[赛尔] 记录 bot 回复失败", exc_info=True)

    @filter.on_llm_request()
    async def enforce_local_source(self, event: AstrMessageEvent, req=None):
        """赛尔号话题：会话粘性 + 请求层工具硬门控 + 按意图精简注入。"""
        if req is None or not self._c("strict_source", True):
            return
        full_msg = getattr(event, "message_str", "") or ""
        msg = full_msg[:300]
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        _explicit_seer = self._looks_seer(msg) or self._focus_active(event)
        _sticky_hit = False
        _sctx = self._topic_state.get(umo)
        if not _explicit_seer:
            _sticky_hit, _sctx = self._topic_state.is_sticky_match(umo, msg)
        _seer_like = _explicit_seer or _sticky_hit
        _min_score = 2 if _seer_like else 6
        _ctx_pets = list(_sctx.recent_pets) if _sctx else None
        try:
            chat_facts = await asyncio.to_thread(
                self.kb.facts_for_chat, msg, 5, min_score=_min_score, context_pets=_ctx_pets
            )
        except Exception:  # noqa: BLE001
            chat_facts = []
        if not _seer_like and not chat_facts:
            logger.debug(f"[赛尔注入] 跳过（非赛尔话题，规则分数不足）msg={msg[:30]!r}")
            return

        _intents = classify_intent(
            full_msg or msg,
            fallback_intents=(_sctx.last_intents if (_sctx and _sticky_hit) else None),
        )
        # 1. 请求层工具拦截：**不裁工具列表**（保前缀缓存），只把联网搜索工具的
        #    handler 换成拦截桩 —— 模型真调了也发不出网络请求（2026-12-15 与 gemini 对齐）。
        #    意图 _intents 只用于下面的 prompt 微卡，不再用来裁工具。
        if self._c("tool_gating_enabled", True):
            try:
                apply_tool_gate(req, is_seer=True, strip_web=True)
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"[赛尔门控] 跳过: {exc}")

        # 2. 跨轮去重：连续追问同一条规则时不再重复贴全文（仅 90 秒内的同一会话生效）
        _recent_topics: set[str] | None = None
        if _sctx and (time.time() - _sctx.last_turn_at) <= 90.0 and _sctx.last_fact_topics:
            _recent_topics = set(_sctx.last_fact_topics)

        logger.info(
            f"[赛尔注入] 进入 msg={msg[:36]!r} explicit={_explicit_seer} "
            f"sticky={_sticky_hit} intents={sorted(_intents)} facts={len(chat_facts)}"
        )
        try:
            from astrbot.core.agent.message import TextPart
            parts = getattr(req, "extra_user_content_parts", None)
            if parts is None:
                logger.warning("[赛尔注入] extra_user_content_parts 为 None，注入失败")
                return
            texts = await asyncio.to_thread(
                build_local_source_texts,
                self.kb,
                msg,
                full_msg,
                chat_facts,
                intents=_intents,
                context_pets=_ctx_pets,
                recent_fact_topics=_recent_topics,
            )
            for txt in texts:
                parts.append(TextPart(text=txt))
            # 3. 更新会话粘性上下文（供下一轮追问继承精灵与意图）
            try:
                _found_pets = await asyncio.to_thread(self.kb.pets_in_text, msg, 2)
            except Exception:  # noqa: BLE001
                _found_pets = []
            self._topic_state.update(
                umo,
                pets=_found_pets,
                intents=_intents,
                fact_topics=[t for t, _ in chat_facts],
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[赛尔知识库] 数据源纪律注入失败: {exc}")


    # ---------------- 私聊自动记规则：确定语句直接落 facts ----------------
    _RULE_VERBS = (
        "必须是", "必须", "就是", "算作", "按", "只认", "只看", "只算",
        "默认", "优先", "不能", "不算", "算", "规则", "定义", "定死",
        "记住", "确认", "定稿", "以后", "一律",
    )
    _QUESTION_HINTS = ("吗", "呢", "?", "？", "多少", "是不是", "有没有", "为什么", "怎么")

    @filter.on_llm_request()
    async def auto_fact_private(self, event: AstrMessageEvent, req=None):
        """私聊里玩家说出确定规则时，自动写入 facts（不额外调模型）。"""
        try:
            if not self._c("auto_fact_from_private", True):
                return
            umo = getattr(event, "unified_msg_origin", "") or ""
            if "FriendMessage" not in umo:
                return
            msg = (getattr(event, "message_str", "") or "").strip()
            if len(msg) < 25 or len(msg) > 600:
                return
            if any(q in msg for q in self._QUESTION_HINTS):
                return
            if not any(v in msg for v in self._RULE_VERBS):
                return
            # 去重：已有高度重合的正文就跳过
            if self.kb.fact_exists_by_content(msg[:40]):
                return
            topic = "私聊确认·" + msg[:18].replace("\n", " ")
            self.kb.remember(topic, msg, source="私聊自动记录")
            logger.info(f"[自动记规则] 已写入 facts：{topic}")
            try:
                from astrbot.core.agent.message import TextPart

                parts = getattr(req, "extra_user_content_parts", None)
                if parts is not None:
                    parts.append(TextPart(text=(
                        f"【已自动记入规则库】{topic}（内容按玩家原话保存）"
                        "。后续回答涉及同一机制时以此为准。"
                    )))
            except Exception:
                pass
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[自动记规则] 跳过：{exc}")

    @filter.on_llm_request()
    async def focus_guard(self, event: AstrMessageEvent, req=None):
        """专注模式：压掉其他插件塞进来的噪音，并声明本轮只谈赛尔机制。"""
        if req is None or not self._focus_active(event):
            return
        try:
            parts = getattr(req, "extra_user_content_parts", None)
            patterns = self._strip_patterns()
            if parts and patterns:
                kept = []
                for part in parts:
                    text = getattr(part, "text", "") or ""
                    if any(pat in text for pat in patterns):
                        continue
                    kept.append(part)
                req.extra_user_content_parts = kept
            parts = getattr(req, "extra_user_content_parts", None)
            if parts is not None:
                from astrbot.core.agent.message import TextPart
                parts.append(TextPart(text=(
                    "【专注模式·赛尔机制】本轮只讨论赛尔号的机制与判定。"
                    "回答前先调用 seer_rules 看解析节点，用 seer_* 工具查事实；"
                    "原文里无法确定的条件不要猜，调用 seer_ask 记下并向玩家提问。"
                )))
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[赛尔知识库] 专注模式注入失败: {exc}")


    @filter.on_llm_request()
    async def dev_note_guard(self, event: AstrMessageEvent, req=None):
        """留言板有新版本时，自动提示一次「去读一下」。

        2026-11-17 鱼片提出：不用他说「看留言」，让 bot 自己发现更新。
        会更好 —— 但**不能每轮都提示**，那样浪费的 token 比手动提醒还贵。
        所以记 mtime：同一版只提示一次，改了才再提示。

        重启后内存清空 → 第一次对话会提示。这也合理：重启通常意味着刚改过东西。

        ★ 2026-11-17 定稿：**只在私聊注入**。
          鱼片试过「群聊也触发」，结论是太麻烦（要处理测试图发哪、
          群友要的图会不会被劫走之类的一堆边界），所以回滚成只私聊。
          群里 @bot 不会让 bot 去看留言板。
        """
        if req is None:
            return
        # 只认私聊 —— 用插件里已有的 _is_private，别自己拼 umo
        try:
            if not self._is_private(event):
                return
        except Exception:  # noqa: BLE001
            return
        try:
            import os as _os

            base = None
            try:
                base = _os.path.dirname(_os.path.abspath(self.kb._kb_path))  # type: ignore[attr-defined]
            except Exception:  # noqa: BLE001
                pass
            cands = []
            if base:
                cands.append(_os.path.join(base, "_dev_note.md"))
                cands.append(_os.path.join(_os.path.dirname(base), "plugin_data",
                                           "astrbot_plugin_seer_expert", "_dev_note.md"))
            path = next((c for c in cands if c and _os.path.isfile(c)), None)
            if not path:
                return

            mtime = _os.path.getmtime(path)
            last = getattr(self, "_dev_note_mtime", 0.0)
            if mtime <= last:
                return          # 同一版，已经提示过了
            self._dev_note_mtime = mtime

            # ★ 2026-11-17（鱼片指出）：**空板子不提示**。
            #   清空留言板同样会改 mtime，原来会让 bot 白读一轮「（空）」。
            #   判据复用 seer_dev_note 里那个，别在这里再写一份（坑 25）。
            try:
                with open(path, "r", encoding="utf-8") as _f:
                    _txt = _f.read()
            except Exception:  # noqa: BLE001
                _txt = ""
            if not self._dev_note_has_pending_items(_txt):
                logger.debug("[赛尔] 留言板变了但没有待验项，不提示")
                return

            import time as _t

            when = _t.strftime("%m-%d %H:%M", _t.localtime(mtime))
            parts = getattr(req, "extra_user_content_parts", None)
            if parts is not None:
                from astrbot.core.agent.message import TextPart

                parts.append(TextPart(text=(
                    f"【开发留言板有更新（{when}）】"
                    "维护那边刚改过插件，里面写了要验证的清单和已知问题。"
                    "本轮回答前先调一次 seer_dev_note 读一下；"
                    "如果这轮只是普通聊天、跟改动无关，读过就行。"
            "**验完之后用 seer_dev_reply 写回结论 —— 它会自动私聊维护方，不用你在群里说。**"
            "**回复群友时绝对不要提留言板、清单、测试这些词** —— 群友看不到那个文件，提了只会莫名其妙。"
                )))
                # ★ 2026-11-17：挂个 pending，下一轮提醒它写回（见 dev_note_followup）
                #   同时记时间戳 —— pending 必须有保质期。
                #   实测 bug：群里说「111」→ bot 读了留言板 → pending=True，
                #   但「111」不需要验东西，它不会写回 → pending 永久为 True
                #   → 之后群里任何人要图，全部掉到私聊，群友以为 bot 坏了。
                self._dev_note_pending = True
                self._dev_note_pending_at = __import__("time").time()
                self._dev_note_hinted = False
                # ★ 注入提示时还不知道清单里有没有活，先置 False。
                #   真正的判定在 seer_dev_note 里（读到内容后才算数）。
                #   不重置的话，上一轮留下的 has_work=True 会继续生效，
                #   群友这轮正常要图也会被劫到私聊。
                self._dev_note_has_work = False
                logger.debug(f"[赛尔] 留言板更新提示已注入（mtime={when}）")
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[赛尔] 留言板更新检查失败（不影响对话）：{exc}")

    @filter.on_llm_request()
    async def dev_note_followup(self, event: AstrMessageEvent, req=None):
        """读过留言板但还没写回 → 下一轮提醒一句「验完记得写」。

        2026-11-17 鱼片问「它不会自己写吗」。不会 —— 工具必须被调用，
        而且「验完」只有模型自己知道。这里只做「提醒」，不替它判断。

        ★ 2026-11-17 定稿：只私聊（跟 dev_note_guard 一致）。
        """
        if req is None:
            return
        # 只认私聊 —— 用插件里已有的 _is_private，别自己拼 umo
        try:
            if not self._is_private(event):
                return
        except Exception:  # noqa: BLE001
            return
        if not getattr(self, "_dev_note_pending", False):
            return
        if getattr(self, "_dev_note_hinted", False):
            return          # 这一版已经提醒过了，别每轮都念
        try:
            parts = getattr(req, "extra_user_content_parts", None)
            if parts is None:
                return
            from astrbot.core.agent.message import TextPart

            parts.append(TextPart(text=(
                "【上次的开发留言板】你读过清单了，如果已经验完，"
                "用 seer_dev_reply 把结论写回去（一行一条，通过的写 ✅、不对的写 ❌+实际值）；"
                "还没验完就不用写，等验完再说。"
            )))
            self._dev_note_hinted = True
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[赛尔] 留言板跟进提醒失败（不影响对话）：{exc}")

    @staticmethod
    def _split(text: str, size: int = 900) -> list[str]:
        """按行切块，避免 QQ 单条消息过长被截断。"""
        text = str(text or "")
        if len(text) <= size:
            return [text]
        chunks, buf = [], ""
        for line in text.splitlines(keepends=True):
            if len(buf) + len(line) > size and buf:
                chunks.append(buf.rstrip())
                buf = ""
            buf += line
            while len(buf) > size:
                chunks.append(buf[:size])
                buf = buf[size:]
        if buf.strip():
            chunks.append(buf.rstrip())
        return chunks or [text]

    def _build_moveset_detail(self, pet_name: str, skills: list[str], pet_id: int = 0) -> str:
        """把固定配招里每个技能的名字/威力/效果原文拼成一段，定型时存库。"""
        cn = {"atk": "攻击", "def": "防御", "sp_atk": "特攻", "sp_def": "特防", "spd": "速度", "hp": "体力"}
        lines = [f"【{pet_name}】定型配招（第五 1 格 + 普通技能）"]
        for i, sk in enumerate(skills, 1):
            # ★ 传 pet_id：解决重名技能认错（「虚妄幻境」有 3 个同名，
            #   艾夏拉的是 #26274 弹控版，不是魔钰那个 85 威力版）
            info = self.kb.skill_info(sk, pet_id=pet_id) or {}
            head = f"{i}. {sk}"
            # ★ 2026-11-06：定型配招也必须标先制/属性，
            #   否则「协议I·激(先制+3)」和「协议II·限(属性先制+1)」看起来一样
            bits = []
            if info.get("power"):
                bits.append(f"威力{info['power']}")
            else:
                bits.append("属性")
            if info.get("priority"):
                bits.append(f"先制{info['priority']:+d}")
            if info.get("pp"):
                bits.append(f"PP{info['pp']}")
            if info.get("accuracy"):
                bits.append(f"命中{info['accuracy']}")
            if bits:
                head += "（" + "，".join(str(b) for b in bits) + "）"
            lines.append(head)
            for eff in info.get("effects") or []:
                lines.append(f"   - {eff}")
        return "\n".join(lines)

    # ---------------- 学习辅助 ----------------

    def _is_private(self, event: AstrMessageEvent) -> bool:
        try:
            return not (event.get_group_id() or "")
        except Exception:
            return False

    def _is_admin_sender(self, event: AstrMessageEvent) -> bool:
        """检查发送者是否为 AstrBot 管理员（用于保护维护/源码工具不被群聊提示词注入滥用）。"""
        try:
            if hasattr(event, "is_admin") and callable(event.is_admin) and event.is_admin():
                return True
        except Exception:
            pass
        qq = self._qq(event)
        if not qq:
            return False
        try:
            admins = self._dev_note_admins()
            return qq in admins
        except Exception:
            return False

    def _qq(self, event: AstrMessageEvent) -> str:
        """取发消息那个人的 QQ 号 —— 兑换鉴权全靠它。

        ★ 不能用 `unified_msg_origin` 的末段：群里那一段是**群号**，会把一整个群
          当成同一个人。也不能用昵称（能改）。只认 sender 的 user_id。
        """
        for getter in (lambda: event.get_sender_id(),
                       lambda: event.message_obj.sender.user_id):
            try:
                v = getter()
                if v:
                    return str(v)
            except Exception:      # noqa: BLE001
                continue
        return ""

    def _cmd_args(self, event: AstrMessageEvent) -> list[str]:
        """取命令后面的参数（按空白切）。

        ★ `message_str` 里**带着命令名本身**，而且用户可能不带 `/`（`绑定 123 pwd`
          也能触发）。所以第一个 token 一律丢掉，别去判断它有没有斜杠 ——
          2026-11-22 就是在这里翻的：不带 `/` 时把 "绑定" 当成了米米号，
          回了一句「米米号看着不对」，实际参数完全没问题。
        """
        parts = (getattr(event, "message_str", "") or "").strip().split()
        return parts[1:]

    def _rules_text(self) -> str:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "rules.md")
        try:
            with open(path, encoding="utf-8") as f:
                text = f.read()
        except OSError:
            return ""
        limit = int(self._c("rules_max_chars", 1200))
        return text[:limit]

    async def _summarize_bg(self, key: str, kind: str, raw: str, src_hash: str) -> None:
        """后台补摘要，失败只写日志。"""
        try:
            computed = await self._summarize(raw)
            if computed:
                self.kb.put_summary(key, kind, src_hash, computed)
                logger.debug(f"[赛尔知识库] 摘要已补齐: {key}")
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[赛尔知识库] 后台摘要失败 {key}: {exc}")

    async def _summarize(self, raw: str) -> str:
        provider = self.context.get_using_provider()
        if provider is None:
            return ""
        prompt = (
            "下面是赛尔号魂印/技能的原文与一份解析节点清单。请把它整理成便于判断的结构化结论。\n"
            "只输出 JSON：{\"trigger\":\"\",\"condition\":\"\",\"effect\":\"\","
            "\"stack\":\"\",\"pve\":\"\",\"unknown\":[\"\"]}\n"
            "要求：每项不超过 20 字；原文里已经写明的（含专属效果的独立定义）必须直接采用，"
            "只有真正缺失的才写进 unknown；禁止猜测；"
            "unknown 最多 3 条，写清要问人的问题。\n\n"
            f"【解析节点】\n{self._rules_text()}\n\n【原文】\n{raw[:1200]}"
        )
        try:
            resp = await provider.text_chat(prompt=prompt, contexts=[])
            text = (getattr(resp, "completion_text", "") or "").strip()
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[赛尔知识库] 总结失败: {exc}")
            return ""
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            return ""
        try:
            data = json.loads(text[start : end + 1])
        except json.JSONDecodeError:
            return ""
        parts = []
        labels = {"trigger": "触发", "condition": "条件", "effect": "效果", "stack": "叠加", "pve": "PVE"}
        for k, label in labels.items():
            v = str(data.get(k) or "").strip()
            if v:
                parts.append(f"{label}={v}")
        unknown = data.get("unknown") or []
        if isinstance(unknown, list) and unknown:
            parts.append("存疑=" + "；".join(str(u)[:30] for u in unknown[:3]))
        return "；".join(parts)

    async def _learn_and_render(self, key: str, kind: str, raw: str, event: AstrMessageEvent) -> str:
        """返回原文；摘要只作为补充，绝不替代原文。

        之前的实现是「有摘要就直接返回摘要」，导致数据库里的原文被永久遮住，
        模型只能看到压缩后的几行字。现在改为：原文永远返回，摘要附在末尾。
        """
        src_hash = hashlib.sha1(raw.encode()).hexdigest()[:16]
        cached = self.kb.get_summary(key)
        summary = ""
        if cached:
            text, old_hash = cached
            if old_hash == src_hash:
                summary = text
            else:
                logger.info(f"[赛尔知识库] {key} 原文有更新，摘要作废")
                self.kb.delete_summary(key) if hasattr(self.kb, "delete_summary") else None
        self.kb.mark_seen(key, kind)

        # 摘要改为后台任务：不再阻塞本次返回（之前每次都要等一次模型调用）
        if not summary and self._c("summary_enabled", True):
            if not (self._c("summary_only_private", True) and not self._is_private(event)):
                if not any(t.get_name() == f"sum:{key}" for t in self._bg_tasks if not t.done()):
                    task = asyncio.create_task(self._summarize_bg(key, kind, raw, src_hash))
                    task.set_name(f"sum:{key}")
                    self._bg_tasks.add(task)
                    task.add_done_callback(self._bg_tasks.discard)

        if summary:
            return raw + "\n【结构化摘要（仅供快速判断，细节以上方原文为准）】" + summary
        return raw

    # ---------------- 工具：精灵 ----------------

    @llm_tool(name="seer_pet")
    async def seer_pet(self, event: AstrMessageEvent, name: str,
                       detail: str = "") -> str:
        """查精灵资料（属性/种族/魂印/技能/简介）。

        Args:
            name(string): 精灵名，支持简称与模糊匹配
            detail(string): 空=只列技能名；"skills"=附技能详情；"moveset"=附配招参考；"all"=全附
        """
        _miss = self._db_missing()
        if _miss:
            return _miss

        # 数据与判定都来自 pet_view（语义层，和 CLI 共用一份）。
        # 2026-11-03 之前这里和 cmd_pet 各写一份判定，改一处漏一处：
        # CLI 加了形态提示 bot 没有、bot 加了老形态警告 CLI 没有，两头都翻过车。
        v = self.kb.pet_view(name)
        if not v:
            return f"未收录精灵「{name}」。请先向在场玩家确认正式名字或编号，再用 seer_remember 记录。"

        sep = chr(10)
        pid = v["pid"]
        pets = v["candidates"]
        max_skills = int(self._c("max_skills", 8))
        lines = []

        if v["moveset"]:
            lines.append("已定型配招：" + "、".join(v["moveset"]))

        # 判定字段：语义层统一给出，两边都必须渲染
        for key in ("alias_chain_hint", "alias_note", "other_aliases_hint",
                    "form_hint", "exact_warn", "sparse_warn"):
            if v.get(key):
                lines.append(v[key])

        # 前两个形态并排（觉醒前/后对照）—— bot 侧特有的排版，只影响详略
        cn = {"atk": "攻击", "def": "防御", "sp_atk": "特攻",
              "sp_def": "特防", "spd": "速度", "hp": "体力"}
        for fpid, fpname in pets[:2]:
            both = self.kb.pet_stats_both(fpid)
            stats = both.get("awakened") or both.get("base") or {}
            groups = self.kb.pet_skills_grouped(fpid)
            skills = (groups["fifth_new"] + groups["fifth_old"]
                      + groups["new_skills"] + groups.get("lv0", []) + groups["legacy"])[:max_skills]
            lines.append(f"【{fpname}】#{fpid} 属性：{self.kb.pet_type(fpid) or '未知'}")
            if stats:
                label = "种族值（觉醒后）" if "awakened" in both else "种族值"
                lines.append(label + "：" + "　".join(f"{cn[k]} {stats.get(k)}" for k in cn))
                if "awakened" in both and "base" in both:
                    b = both["base"]
                    lines.append("觉醒前：" + "　".join(f"{cn[k]} {b.get(k)}" for k in cn))
            for f in (self.kb.pet_soulmark_forms(fpid) or []):
                tag = "当前生效" if f.get("primary") else "原始/参考"
                body = f["desc"] if f.get("primary") else f["desc"][:90] + "…"
                lines.append(f"魂印（{tag}·{f['form']}·{f['pve']}）：{body}")
            for u in (self.kb.pet_partner_upgrade(fpid) or []):
                lines.append(
                    f"羁绊强化「{u['group']}」（需{u['need']}只）："
                    f"原→{u['before'][:70]}｜后→{u['after'][:70]}"
                )
            # ★ 2026-11-17：这两段以前会整段重复 —— mentioned_effects 基本是
            #   pet_effects 的子集，两行写一样的内容，白占一倍篇幅（bot 报的 B2 瑕疵）。
            #   现在：专属效果表里已有的不再重复，多个魂印提到同一效果也只写一次。
            effects = self.kb.pet_effects(fpid) or []
            _have = {str(e.get("name") or "") for e in effects}
            expanded, _seen = [], set(_have)
            for m in (self.kb.pet_soulmarks(fpid) or []):
                for eff in (self.kb.mentioned_effects(fpid, m) or []):
                    _nm = str(eff.get("name") or "")
                    if not _nm or _nm in _seen:
                        continue
                    _seen.add(_nm)
                    expanded.append(f"{eff['name']}={eff['desc']}")
            if expanded:
                lines.append("魂印里提到的专属效果：" + "；".join(expanded))
            if effects:
                lines.append("专属效果：" + "；".join(f"{e['name']}={e['desc']}" for e in effects))
            if skills:
                # ★ Lv0 技能单独点名（2026-11-03）：
                #   Lv0 = 靠道具/兑换开启的后期补强（零时诳语、王·联盟审判…），
                #   混在普通技能里会被忽略，所以先单列再列其余。
                _lv0 = [s for s in skills if s.get("level") == 0]
                _rest = [s for s in skills if s.get("level") != 0]
                if _lv0:
                    lines.append(
                        "★ Lv0·道具开启的补强技能（重点看，容易漏）："
                        + "；".join(str(s["name"]) for s in _lv0)
                    )
                brief = "；".join(
                    f"{s['name']}({'PP' + str(s['pp']) if s['pp'] else ''}"
                    + (f"，威力{s['power']}" if s["power"] else "")
                    + ")"
                    for s in _rest
                )
                lines.append("技能（第五只带一个，一般带新）：" + brief)

                # ★ 2026-11-18：detail="skills" 时把每个技能的本体一起带上。
                #   bot 实测「查一只精灵要 8 次调用」（pet → moveset → skill×5 → soulmark），
                #   主要原因就是技能效果得逐个查。这里一次性给齐，每条只留名字/属性/效果，
                #   规则和术语注入跳过（那是 seer_skill 单查才有意义的东西）。
                if str(detail or "").strip().lower() in ("skills", "all"):
                    lines.append("")
                    lines.append("各技能详情（精简版；要完整规则再 seer_skill 单个查）：")
                    for _s in skills[:6]:
                        _nm = str(_s.get("name") or "")
                        if not _nm:
                            continue
                        try:
                            _sv = self.kb.skill_view(_nm)
                        except Exception:  # noqa: BLE001
                            continue
                        if not _sv.get("found"):
                            continue
                        _h = [f"【{_sv['name']}】{_sv['type']}系"]
                        if _sv["power"]:
                            _h.append(f"威{_sv['power']}")
                        if _sv["pp"]:
                            _h.append(f"PP{_sv['pp']}")
                        if _sv["accuracy"] is not None:
                            _h.append(f"命中{_sv['accuracy']}")
                        if _sv["priority"]:
                            _h.append(f"先制+{_sv['priority']}")
                        if _sv["must_hit"]:
                            _h.append("必中")
                        if _sv["category"] and _sv["category"] != "?":
                            _h.append(_sv["category"])
                        lines.append("- " + "｜".join(_h))
                        _eff = _sv.get("effects") or []
                        for _e in _eff[:3]:
                            lines.append("    " + str(_e)[:110])
                        if len(_eff) > 3:
                            lines.append(f"    （还有 {len(_eff) - 3} 条效果）")
            intro = self.kb.pet_intro(fpid)
            if intro:
                lines.append("简介：" + intro[:80])

        # ★ 2026-11-18：detail="moveset" / "all" 时把配招参考一起带上。
        #   日志实测 seer_pet → seer_moveset 连调 3 次（反向也 3 次），
        #   「配什么招」本来就是「这只精灵怎么样」的一部分。
        #   seer_moveset 有 492 行（含配招模板规则），这里直接调它、不复制逻辑。
        _scope = str(detail or "").strip().lower()
        if _scope in ("moveset", "all"):
            try:
                _mv = await self.seer_moveset(event, name)
            except Exception:  # noqa: BLE001
                _mv = ""
            if _mv and not str(_mv).startswith("未收录"):
                lines.append(sep + "【配招参考】")
                lines.append(str(_mv))

        raw = sep.join(lines)
        result = await self._learn_and_render(f"pet:{pid}", "pet", raw, event)
        # 2026-11-16 鱼片定的：seer_pet 是「查资料」，facts 正文不自动铺出来
        #   （实测占输出 23%~55%，平均 40%；而且每轮对话 facts_for_chat 已经
        #     按话题注入过一次，这里再全文带一遍就是重复烧 token）。
        #   只留一行提示，群友真问机制时模型自己调 seer_recall / seer_term。
        if v["pet_rules"]:
            result += sep + f"（另有 {len(v['pet_rules'])} 条玩家实测规则，问机制时用 seer_recall 按关键词查）"
        effects = self.kb.pet_effects(pid)
        if effects and "专属效果" not in result:
            result += sep + "专属效果：" + "；".join(
                f"{e['name']}={e['desc'][:90]}" for e in effects
            )
        return result


    @llm_tool(name="seer_skill")
    async def seer_skill(self, event: AstrMessageEvent, name: str,
                         brief: bool = False) -> str:
        """查询技能详情：威力、命中、PP、先制、效果文本（含〔固有〕〔命中〕标记）。

        默认会附上「玩家已确认的规则 / 赛尔专门词 / 官方词条定义」，那部分常有 1500+ 字。
        只是想知道这个技能干什么用，传 brief=True 只回技能本体（几十字）。

        Args:
            name(string): 技能名，支持模糊匹配
            brief(boolean): 只要技能本体，不附规则和术语解释。批量看技能时用这个
        """
        _miss = self._db_missing()
        if _miss:
            return _miss
        # 基础信息与「查不到时说什么」都来自 skill_view（语义层，和 CLI 共用）
        v = self.kb.skill_view(name)
        if not v["found"]:
            return v.get("empty_hint") or f"未收录技能「{name}」。"

        parts = [f"【{v['name']}】{v['type']}系"]
        if v["power"]:
            parts.append(f"威力{v['power']}")
        if v["pp"]:
            parts.append(f"PP{v['pp']}")
        if v["accuracy"] is not None:
            parts.append(f"命中{v['accuracy']}")
        if v["priority"]:
            parts.append(f"先制{v['priority']}")
        if v.get("atk_num") and v["atk_num"] != 1:
            parts.append(f"攻击{v['atk_num']}次")
        if v["must_hit"]:
            parts.append("必中")
        if v["category"] and v["category"] != "?":
            parts.append(v["category"])
        crit = v.get("crit_rate")
        if crit == 6.25:
            parts.append("暴击率 1/16")
        elif crit and crit != 1:
            parts.append(f"暴击率 ×{crit}")
        head = "｜".join(parts)

        effects = v["effects"]
        body = ("\n效果：\n" + "\n".join(f"- {x}" for x in effects)) if effects else (
            ("\n效果：" + v["info"]) if v["info"] else "\n（该技能无附加效果文本）"
        )
        # 连击提示：句首那个数字经常不是最终次数
        _ch = v.get("combo_hint")
        if _ch:
            body += ("\n连击：句首 " + str(_ch["base"])
                     + ("（固定）" if _ch["fixed"] else "（**带修正，不能直接用**）")
                     + "\n  原文：" + _ch["text"])
            if _ch.get("warn"):
                body += "\n  ⚠ " + _ch["warn"]

        # 复合技能：本技能「拥有别的技能的效果」时，把被引用的技能一并列出。
        # 不做这步，模型只能看到一句「拥有 A、B、C 中前 N 个」，
        # 然后要去逐个调 seer_skill（7 个就是 7 次），实测极易漏查或只答前半句。
        _refs = v.get("referenced") or []
        if _refs:
            _kind = "（构造效果）" if any(r.get("via") == "构造" for r in _refs) else ""
            body += f"\n★ 本技能引用了 {len(_refs)} 个技能{_kind}："
            for _r in _refs:
                _pw = f"威{_r['power']}（按25%计）" if _r.get("power") else "威0"
                body += f"\n- {_r['name']} {_pw}"
            body += "\n⚠ 只继承「效果」与 25% 威力值，先制/命中/PP 这些技能属性不继承"
            body += ("\n★ 按原文「每获得1层」＝累计获得计数：获得过 N 层就永久拥有前 N 个，"
                     "层数每回合减半只影响神灵系/免PP/反伤，不回退已解锁的效果。")

        raw = ("【数据源】SeerAPI 本地库 " + str(v["name"]) + chr(10) + head + body)
        result = await self._learn_and_render(f"skill:{v['name']}", "skill", raw, event)
        # ★ 2026-11-18：brief 就停在这 —— 下面三段（规则/术语/词条）常有 1500+ 字，
        #   批量看技能时纯属噪音（实测 5 个技能 7500 字，本体只占 400）。
        if brief:
            return result
        words = [v["name"]] + [w for w in ("魇昧", "异常", "镜", "衍化", "先制") if w in (raw or "")]
        rules = self.kb.facts_search(" ".join(words), 5)
        if rules:
            result += chr(10) + "【玩家已确认的规则（优先于推断）】" + chr(10) + chr(10).join(
                f"- {t}：{c[:200]}" for t, c in rules
            )
        ann = self.kb.annotate_terms(raw)
        if ann:
            result += chr(10) + "【赛尔专门词·读原文必看】" + chr(10) + chr(10).join(ann)
        result += self._glossary_block(raw)
        return result


    def _glossary_block(self, raw: str, max_n: int = 4) -> str:
        """把文本里出现的官方词条定义拼成附加块（无命中时返回空串）。

        为什么不靠模型自觉：模型对「最优系别 / 未触发 / 之后」这类术语
        极易凭日常语感解释。这里由系统强制附上手册 glossary_entry 的官方定义。
        kind=1（专属名词）是归一化概要，可能与具体魂印原文有出入，故特别标注。

        ★ 2026-11-04 补回：本方法在某次 main.py 合并时连同定义一起丢失，
          但 seer_skill 等三处仍在调用，导致每次查技能都抛
          AttributeError: 'SeerExpertPlugin' object has no attribute '_glossary_block'，
          bot 只能对外说「库抽风了」。定义从 main.py.bak-beforemerge2 原样恢复。
        """
        try:
            terms = self.kb.glossary_terms_in(raw, max_n=max_n)
        except Exception:
            return ""
        if not terms:
            return ""
        lines = ["\n【官方词条定义·以此为准】"]
        for t in terms:
            lines.append(f"- {t['name']}（{t['kind_label'][:30]}）：{t['desc'][:200]}")
        if any(t["kind"] == 1 for t in terms):
            lines.append(
                "※ 上面标「专属名词·归一化描述」的是概要，**具体精灵以魂印原文为准**"
                "（词条可能放大主体范围）。"
            )
        return "\n".join(lines)

    @llm_tool(name="seer_moveset")
    async def seer_moveset(self, event: AstrMessageEvent, name: str) -> str:
        """查询精灵的配招参考：第五技能（新旧二选一）、本次新增技能、其余可选技能。

        Args:
            name(string): 精灵名，支持简称
        """
        return build_moveset_report(self.kb, name, self._build_moveset_detail)

    @llm_tool(name="seer_set_moveset")
    async def seer_set_moveset(self, event: AstrMessageEvent, pet: str, skills: str) -> str:
        """把玩家确认过的配招固定下来（第五 1 格 + 普通技能最多 4 格，共 5 格）。

        Args:
            pet(string): 精灵名
            skills(string): 技能名，用空格或顿号分隔，例如「王·冥津哑噤 丧月之夜 雾影界天」
        """
        pets = self.kb.find_pets(pet)
        if not pets:
            return f"没查到精灵「{pet}」，先确认名字。"
        pid, pname = pets[0]
        raw = str(skills or "").replace("、", " ").replace("，", " ").replace(",", " ")
        picks = [x for x in raw.split() if x]
        if not picks:
            return "没解析出技能名。"
        groups = self.kb.pet_skills_grouped(pid)
        owned = {x["name"] for v in groups.values() for x in v}
        fifth_names = {y["name"] for y in groups["fifth_new"] + groups["fifth_old"]}
        unknown = [x for x in picks if x not in owned]
        if unknown:
            return "这些技能不属于该精灵：" + "、".join(unknown)
        fifths = [x for x in picks if x in fifth_names]
        if len(fifths) > 1:
            return "第五只能带一个：" + "、".join(fifths)
        if len(picks) - len(fifths) > 4:
            return "普通技能最多 4 个，第五单独占一格。"
        self.kb.set_moveset(pid, picks, detail=self._build_moveset_detail(pname, picks, pid))
        return f"已定型「{pname}」配招：" + "、".join(picks)

    @llm_tool(name="seer_soulmark")
    async def seer_soulmark(self, event: AstrMessageEvent, keyword: str) -> str:
        """按关键词检索魂印效果文本，例如「受到攻击伤害减少」。

        Args:
            keyword(string): 精灵名或魂印效果里的关键词
        """
        pets = self.kb.find_pets(keyword)
        if pets:
            pid, pname = pets[0]
            # ① 手册优先：effectIcon 里的魂印条目（tips + come）
            manual = self.kb.soulmark_manual_by_pet(pid, 6)
            if manual:
                # 规则：有觉醒/强化版就取觉醒后那版，觉醒前不参与判定
                adv = [
                    m for m in manual
                    if (m.get("is_adv") or 0) or (m.get("intensify") or 0)
                ]
                picked, skipped = (adv, len(manual) - len(adv)) if adv else (manual, 0)
                lines = [f"【{pname}】魂印（手册）"]
                if adv:
                    lines.append(
                        f"（已取觉醒/强化后版本；觉醒前 {skipped} 条按规则不参与判定）"
                    )
                for m in picked:
                    extra = []
                    if m.get("intensify"):
                        extra.append("强化版")
                    if m.get("is_adv"):
                        extra.append("觉醒/进阶")
                    if m.get("come"):
                        extra.append(f"来源：{m['come']}")
                    suffix = f"（{'，'.join(extra)}）" if extra else ""
                    lines.append(f"- {m['desc']}{suffix}")
                # 手册命中后，再用 SeerAPI 补强化/羁绊信息（有就加，没有不报错）
                try:
                    forms = self.kb.pet_soulmark_forms(pid)
                except Exception:
                    forms = []
                if forms:
                    prim = [f for f in forms if f.get("primary")]
                    shown = prim if prim else forms[:4]
                    lines.append("〔SeerAPI 补充〕")
                    for f in shown:
                        flag = "当前生效" if f.get("primary") else "原始/参考"
                        lines.append(f"- [{flag}·{f['form']}] {f['desc']}")
                effects = self.kb.pet_effects(pid)
                if effects:
                    lines.append("〔专属效果〕")
                    lines += [f"- {e['name']}：{e['desc']}" for e in effects]
                raw = "\n".join(lines)
                result = await self._learn_and_render(f"soulmark:{pid}", "soulmark", raw, event)
                rules = self.kb.facts_for_pet(pname)
                if rules:
                    result += "\n【玩家已确认的规则（优先于原文推断）】\n" + "\n".join(
                        f"- {t}：{c[:200]}" for t, c in rules
                    )
                ann = self.kb.annotate_terms(raw)
                if ann:
                    result += "\n【赛尔专门词·读原文必看】\n" + "\n".join(ann)
                result += self._glossary_block(raw)
                return result

            # ② SeerAPI 兜底
            forms = self.kb.pet_soulmark_forms(pid)
            if forms:
                raw = f"【{pname}】魂印：\n" + "\n".join(
                    f"- [{"当前生效" if f.get('primary') else "原始/参考"}·{f['form']}·{f['pve']}] {f['desc'] if f.get('primary') else f['desc'][:90] + '…'}" for f in forms
                )
                for u in self.kb.pet_partner_upgrade(pid):
                    raw += (
                        f"\n羁绊强化「{u['group']}」（需{u['need']}只）："
                        f"\n  原：{u['before']}\n  后：{u['after']}"
                    )
                effects = self.kb.pet_effects(pid)
                if effects:
                    raw += "\n专属效果：\n" + "\n".join(f"- {e['name']}：{e['desc']}" for e in effects)
                result = await self._learn_and_render(f"soulmark:{pid}", "soulmark", raw, event)
                rules = self.kb.facts_for_pet(pname)
                if rules:
                    result += "\n【玩家已确认的规则（优先于原文推断）】\n" + "\n".join(
                        f"- {t}：{c[:200]}" for t, c in rules
                    )
                if effects and "专属效果" not in result:
                    result += "\n专属效果：" + "；".join(
                        f"{e['name']}={e['desc'][:90]}" for e in effects
                    )
                ann = self.kb.annotate_terms(raw)
                if ann:
                    result += "\n【赛尔专门词·读原文必看】\n" + "\n".join(ann)
                result += self._glossary_block(raw)
                return result
        manual = self.kb.soulmark_manual_search(keyword, 5)
        if manual:
            lines = [f"【魂印·{keyword}（手册）】"]
            for m in manual:
                src = f"（来源：{m['come']}）" if m.get("come") else ""
                lines.append(f"- {m['desc']}{src}")
            return "\n".join(lines)
        hits = self.kb.term(keyword)
        marks = [h for h in hits if h["kind"] == "魂印"]
        if marks:
            return "\n".join(f"- {h['desc']}" for h in marks[:5])
        return f"没有找到与「{keyword}」相关的魂印。可以问一下具体是哪只精灵的魂印，我再查。"


    @llm_tool(name="seer_mintmark")
    async def seer_mintmark(self, event: AstrMessageEvent, keyword: str,
                            pet: str = "") -> str:
        """查刻印完整数值（含隐藏属性）。问「某精灵装哪三个」用 seer_mint。

        Args:
            keyword(string): 刻印名/系列+方向（九天攻/圣战体）/外号/冠名（火王冠名）——整词原样传，勿拆词
            pet(string): 可选，按精灵流派自动选物攻或特攻版（空则全列）
        """
        return format_mintmark_report(
            self.kb, keyword, pet=pet, db_missing_msg=self._db_missing()
        )

    @llm_tool(name="seer_equip")
    async def seer_equip(self, event: AstrMessageEvent, target: str) -> str:
        """查单件套装/称号/目镜的六项具体加成与套装战斗效果（多件对比用 seer_equip_compare）。

        Args:
            target(string): 套装/称号/目镜名，支持简称（圣芒/晨曦/裁决/神话/漫游者-AH）
        """  # noqa: D301
        return format_equip_report(self.kb, target)

    _CODE_ROOTS = _DEV_CODE_ROOTS
    _CODE_EXTS = _DEV_CODE_EXTS

    def _resolve_code_path(self, rel: str) -> tuple[str | None, str]:
        return _svc_resolve_code_path(
            rel,
            os.path.dirname(os.path.abspath(__file__)),
            code_roots=self._CODE_ROOTS,
            code_exts=self._CODE_EXTS,
        )

    @llm_tool(name="seer_equip_compare")
    async def seer_equip_compare(self, event: AstrMessageEvent,
                                 suits: str = "", titles: str = "",
                                 eyes: str = "") -> str:
        """横向对比多件套装/称号/目镜的六项加成（按六项和降序并标最高）。

        Args:
            suits(string): 套装名，逗号分隔（如 圣芒,裁决）
            titles(string): 称号名，逗号分隔（如 星光之旅,神话）
            eyes(string): 目镜名，逗号分隔（如 漫游者-AH,漫游者-AS）
        """
        return format_equip_compare(self.kb, suits=suits, titles=titles, eyes=eyes)

    @llm_tool(name="seer_dev_reply")
    async def seer_dev_reply(self, event: AstrMessageEvent, text: str) -> str:
        """将按开发留言板验证后的结论覆写回反馈文件（限管理员；上限 4000 字，普通聊天勿调）。

        Args:
            text(string): 简洁 markdown 结论，一行一条（✅/❌/新发现）
        """
        if not self._is_admin_sender(event):
            return "该工具仅限管理员在维护流程中使用。"
        base = ""
        try:
            base = os.path.dirname(os.path.abspath(self.kb._kb_path))  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            base = ""
        ok, info = _svc_write_dev_reply(base, text)
        if not ok:
            return info["error"]
        self._dev_note_pending = False
        self._dev_note_hinted = False
        logger.info(f"[赛尔] bot 写了测试反馈（{info['chars']} 字）→ {info['path']}")

        notified = 0
        try:
            from astrbot.core.message.components import Plain
            from astrbot.core.message.message_event_result import MessageChain

            msg = (
                f"【测试反馈】我刚写回了一版（{info['now']}，{info['chars']} 字 / {info['lines']} 行）\n\n"
                f"{info['brief']}\n\n"
                f"（完整内容在 _dev_reply.md，维护方跑 check_reply.py 能读到）"
            )
            for qq in self._dev_note_admins():
                try:
                    await self.context.send_message(
                        f"onebot:FriendMessage:{qq}",
                        MessageChain([Plain(msg)]),
                    )
                    notified += 1
                except Exception as exc:  # noqa: BLE001
                    logger.debug(f"[赛尔] 反馈通知发不到 {qq}: {exc}")
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[赛尔] 反馈通知整体失败（不影响写回）：{exc}")
        if notified:
            logger.info(f"[赛尔] 已把反馈摘要私聊给 {notified} 个管理员")
        return f"已写回给维护方（{info['chars']} 字，{info['now']}）。他们下次改代码时会先看这个。"

    @staticmethod
    def _dev_note_has_pending_items(txt: str) -> bool:
        """留言板里「当前待验项」那节，到底有没有实质内容。

        2026-11-17 加。用来区分两种状态：
          · 清单写着「（空）」或只有标题   → False，图照常发当前会话
          · 清单里真有几条要验的         → True，测试期间图改发私聊

        判断只看「当前待验项」这一节，别的地方（已知未修、怎么回写）不算活。
        """
        import re as _re2

        if not txt:
            return False

        # 取「当前待验项」到下一个 ## 之间的内容
        # ★ 2026-11-17：标题允许带后缀（「## 当前待验项（1 条）」也算），
        #   原来要求标题正好是这四个字，带后缀就整节匹配不到 → 有待验项也判空。
        m = _re2.search(r"^##\s*当前待验项[^\n]*$(.*?)(?=^##\s|\Z)", txt,
                        _re2.M | _re2.S)
        if not m:
            return False
        body = m.group(1)

        # 明确的「空」标记：**该节第一行非空内容以（空）开头**就算空。
        # ★ 2026-11-17 三次修正的最终形态：
        #   ① 子串判断 → 正文引用「（空）」也判空（有待验项时不提示）
        #   ② 要求独占整行 → AGENTS 示范的 `**（空）** —— 没有需要你测的东西`
        #      自带后缀，真·空板反而判成有活
        #   现在：只看第一行开头，后面跟不跟说明都行。
        _body_lines = [x for x in body.split("\n") if x.strip()]
        if _body_lines and _re2.match(r"^\s*\*{0,2}[（(]空[）)]", _body_lines[0]):
            return False

        # 去掉 markdown 装饰后还剩几行实质内容
        lines = []
        for ln in body.split("\n"):
            t = ln.strip()
            if not t:
                continue
            if t.startswith("---") or t.startswith(">"):
                continue
            # 去掉标题/空壳标记
            t2 = _re2.sub(r"^#+\s*", "", t)
            if not t2 or t2 in ("（空）", "(空)", "——", "无"):
                continue
            lines.append(t2)

        # 有一行实质内容就算有活。
        # ★ 2026-11-17 原来要求 >=2，导致「只有 1 条待验项」的板子被判空、
        #   bot 收不到提示 —— 而单条改动恰恰是最常见的情形。
        return len(lines) >= 1

    def _dev_note_admins(self) -> list[str]:
        """取「开发通知收件人」的 QQ 号，只认纯数字。

        2026-11-17 改：优先读插件配置的 `dev_notify_qq`。
        原因：admins_id 里混着 bot 自己的号，
        直接发就成了「自己给自己发私聊」。
        但**不能**从 admins_id 里删掉 bot 自己 —— 那可能影响它的管理员权限判定。

        所以加一层专用配置：
            dev_notify_qq = "<你的QQ号>"      ← 开发通知只发给这个号
        没配的话才回落 admins_id（用旧行为，但也没办法区分 bot 自己）。

        路径从 self.kb._kb_path 上溯 —— 那个是运行时真正读到的库，
        往上一层层拼得到 cmd_config.json（坑 24 的老办法，别用 __file__）。
        """
        import json as _json
        import os as _os
        import re as _re

        # 2026-11-17 实测教训：
        #   把 dev_notify_qq 写进 astrbot_plugin_seer_expert_config.json 是**没用的** ——
        #   插件没有 _conf_schema.json，AstrBot 重启时按自己的 schema 重写配置，
        #   未声明的项直接被丢掉（加了 17 项，重启后变回 16 项，值变 None）。
        #
        #   所以改存 plugin_data 下自己的文件，那个目录 AstrBot 不管。
        _raw = ""

        # ① _dev_notify.json（首选，唯一可靠的持久化位置）
        try:
            _kb_path = getattr(getattr(self, "kb", None), "_kb_path", None)
            if _kb_path:
                _base = _os.path.dirname(_os.path.abspath(str(_kb_path)))
                _f = _os.path.join(_base, "_dev_notify.json")
                if _os.path.isfile(_f):
                    with io.open(_f, encoding="utf-8-sig") as _fh:
                        _jd = _json.load(_fh)
                    _v = _jd.get("qq")
                    if isinstance(_v, list):
                        _raw = ",".join(str(x) for x in _v)
                    else:
                        _raw = str(_v or "")
        except Exception:  # noqa: BLE001
            _raw = ""

        # ② 环境变量（一次性覆盖 / 测试用）
        if not _raw:
            _raw = str(_os.environ.get("SEER_DEV_NOTIFY_QQ") or "")

        # ③ self.cfg（哪天加了 schema 就能用）
        if not _raw:
            try:
                _cfg = getattr(self, "cfg", None)
                if _cfg is not None:
                    _raw = str(_cfg.get("dev_notify_qq") or "")
            except Exception:  # noqa: BLE001
                _raw = ""

        if _raw:
            _picked = [x.strip() for x in _re.split(r"[,\s]+", _raw)
                       if _re.fullmatch(r"\d{5,12}", x.strip())]
            if _picked:
                logger.debug(f"[赛尔] 开发通知只发给: {_picked}")
                return _picked

        # ② 没配 → 回落 admins_id（旧行为）
        cands: list[str] = []
        kb_path = None
        try:
            kb_path = getattr(getattr(self, "kb", None), "_kb_path", None)
        except Exception:  # noqa: BLE001
            kb_path = None

        tries = []
        if kb_path:
            d = _os.path.dirname(_os.path.abspath(str(kb_path)))
            for _ in range(5):
                tries.append(_os.path.join(d, "cmd_config.json"))
                d = _os.path.dirname(d)
        env_inst = _os.environ.get("ASTRBOT_INSTANCE") or _os.environ.get("ASTRBOT_ROOT")
        if env_inst:
            tries.append(_os.path.join(env_inst, "core", "data", "cmd_config.json"))

        for p in tries:
            if not _os.path.isfile(p):
                continue
            try:
                with io.open(p, encoding="utf-8-sig") as f:
                    d2 = _json.load(f)
                cands = list(d2.get("admins_id") or [])
                if cands:
                    break
            except Exception:  # noqa: BLE001
                continue

        return [str(x) for x in cands if _re.fullmatch(r"\d{5,12}", str(x))]

    async def _send_image(self, event, path: str, label: str = "") -> bool:
        """把图片发到当前会话。返回是否至少发出去一次。

        2026-11-17 定稿：图永远发当前会话，没有任何「改发别处」的分支。
        曾经试过「测试期间改发私聊」（靠 _dev_note_pending 判断），
        但那个方案要维护 pending 时效、留言板是否有活、群友要图会不会被劫走
        等一堆边界，最后整个回滚了 —— 现在只在私聊触发留言板检测，
        测试本来就发生在私聊里，不需要特殊处理发图去向。
        """
        import os as _os
        import tempfile as _tf

        # ★ 2026-11-17：两种输入都支持。
        #   str   → 当文件路径（seer_config_card / roster / tier_list 传的是路径）
        #   bytes → 当图片数据，写到临时文件再发（seer_pool / seer_vote 传的是 bytes）
        #
        #   之前只认路径，导致 pool/vote 那 4 处调用静默失败
        #   （os.path.isfile(bytes) 返回 False，函数直接 return，连警告都没有）。
        _tmp_to_clean = None
        if isinstance(path, (bytes, bytearray)):
            try:
                fd, _tmp = _tf.mkstemp(prefix=(label or "seer_img_"), suffix=".png")
                _os.close(fd)
                with open(_tmp, "wb") as _f:
                    _f.write(bytes(path))
                path = _tmp
                _tmp_to_clean = _tmp
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[seer_expert] 图片字节写临时文件失败: {exc}")
                return False

        if not path or not _os.path.isfile(path):
            return False

        try:
            from astrbot.core.message.components import Image as ImageComp
            from astrbot.core.message.message_event_result import MessageChain
        except Exception:  # noqa: BLE001
            try:
                from astrbot.core.message.message_result import MessageChain  # type: ignore
                from astrbot.core.message.components import Image as ImageComp  # type: ignore
            except Exception:  # noqa: BLE001
                return False

        umo = str(getattr(event, "unified_msg_origin", "") or "")
        if not umo:
            return False

        # ★ 2026-11-17：发送失败重试一次。
        #
        #   日志实证 06:12:15（完整措辞）：
        #     <ActionFailed status='failed' retcode=100 data=None
        #      wording='highway upload transport failed after 3 attempts
        #               (cmdId=1003 chunk=893918/893918 offset=0): Error: read ECONNRESET'>
        #
        #   所以根因是 **ECONNRESET —— NapCat 往 QQ 服务器传图时连接被重置**，
        #   不是「发图太频繁」（我一开始猜的那个），也不是「缓存没就绪」
        #   （bot 一开始猜的那个）。两个归因都不准。
        #
        #   典型诱因：图比较大（这张 765 KB → base64 后 893 KB）、网络抖动。
        #   ECONNRESET 是偶发的，隔一会儿重发通常就好 —— 所以重试是对的。
        #   但重试只能救「偶发网络错误」，图太大这种根因治不了。
        import asyncio as _aio

        _last_exc = None
        try:
            for _attempt in (1, 2):
                try:
                    chain = MessageChain(chain=[ImageComp.fromFileSystem(path)])
                    await self.context.send_message(umo, chain)
                    if _attempt > 1:
                        logger.info(
                            f"[seer_expert] 图片第 {_attempt} 次发送成功"
                            f"{f'（{label}）' if label else ''}"
                        )
                    return True
                except Exception as exc:  # noqa: BLE001
                    _last_exc = exc
                    _s = str(exc)
                    _retryable = ("retcode=100" in _s) or ("ActionFailed" in _s)
                    if _attempt == 1 and _retryable:
                        logger.info(
                            f"[seer_expert] 图片上传失败（NapCat 侧网络问题，非频控），"
                            f"1.5 秒后重试{f'（{label}）' if label else ''}: {_s[:110]}"
                        )
                        await _aio.sleep(1.5)
                        continue
                    break
            logger.warning(
                f"[seer_expert] 图片发送失败{f'（{label}）' if label else ''}: {_last_exc}"
            )
            return False
        finally:
            # 由本函数创建的临时文件，不管成功失败都清掉
            # （Windows 上 AstrBot 已经把图读进内存了，删文件不影响发送）
            if _tmp_to_clean:
                try:
                    _os.unlink(_tmp_to_clean)
                except OSError:
                    pass

    @llm_tool(name="seer_dev_note")
    async def seer_dev_note(self, event: AstrMessageEvent) -> str:
        """只读查看维护方写的开发留言板（限管理员主动要求时调用，普通聊天勿调）。"""
        import os as _os

        if not self._is_admin_sender(event):
            return "开发留言板仅限管理员查看。"

        # 留言板放在 plugin_data 里，和 kb.sqlite 同级
        try:
            base = _os.path.dirname(_os.path.abspath(self.kb._kb_path))  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            base = _os.path.join(_os.path.dirname(_os.path.dirname(
                _os.path.abspath(__file__))), "plugin_data", "astrbot_plugin_seer_expert")

        for cand in (
            _os.path.join(base, "_dev_note.md"),
            _os.path.join(_os.path.dirname(base), "plugin_data",
                          "astrbot_plugin_seer_expert", "_dev_note.md"),
        ):
            if _os.path.isfile(cand):
                try:
                    with io.open(cand, encoding="utf-8", errors="replace") as _fh:
                        txt = _fh.read().strip()
                except OSError as exc:
                    return f"留言板读不了：{exc}"
                mtime = _os.path.getmtime(cand)
                import datetime as _dt

                when = _dt.datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M")
                if not txt:
                    return f"留言板（{when}）现在是空的。"
                # 太长就截断 —— 留言板是给人看的清单，不需要整篇进上下文
                # 2026-11-17：3000 不够用（实际 3580 字，bot 少看了 580 字，
                #             连「已知未修」整节都没读到），提到 8000。
                #             ⚠ 如果又撞上限，先精简留言板，别一味调大 ——
                #             整篇进上下文每轮都要花 token。
                if len(txt) > 8000:
                    txt = txt[:8000] + "\n\n……（后面还有，让维护那边精简一下）"

                # ★ 2026-11-17：读留言板这个动作本身，也要刷新 pending 的保质期。
                #   因为「读了清单」= 「即将按清单做事」，
                #   从这一刻起算 10 分钟才合理（原来只在注入提示时计时，
                #   如果 bot 隔了 9 分钟才真去读，剩 1 分钟就过期了）。
                #
                # ★★ 同日再改：pending 和「有没有活要干」拆成两个标志。
                #   `_dev_note_pending` 只表示「读过还没写回」（给 dev_note_followup 提醒用）；
                #   `_dev_note_has_work` 才表示「真在按清单验东西」（给 _send_image 决定发哪）。
                #
                #   不拆的后果：留言板清空成「（空）」时，bot 读了也 pending=True，
                #   但永远不会写回 → pending 挂满 10 分钟 →
                #   这段窗口里群里任何人要图都会掉到鱼片私聊，群友看不到。
                _has_work = False
                try:
                    self._dev_note_pending = True
                    self._dev_note_pending_at = __import__("time").time()
                    _has_work = self._dev_note_has_pending_items(txt)
                    self._dev_note_has_work = _has_work
                except Exception:  # noqa: BLE001
                    pass

                # ★ 2026-11-17（鱼片 21:47 指出）：**没有待验项时别回全文**。
                #   板子不是空文件（「当前待验项」（空）+「结案留档」都是正文），
                #   原来会整篇进上下文 —— 结案留档是给人看的，bot 不需要。
                if not _has_work:
                    return (f"【开发留言板 · {when}】当前待验项：**（空）** —— "
                            f"没有需要你验证的东西，不用再读全文"
                            f"（文件 {len(txt)} 字，其中是给维护方看的结案留档）。")

                return f"【开发留言板 · {when}】\n\n{txt}"

        return ("留言板还没建。维护那边会在 `plugin_data/astrbot_plugin_seer_expert/"
                "_dev_note.md` 里写东西。")

    @llm_tool(name="seer_read_code")
    async def seer_read_code(self, event: AstrMessageEvent, path: str = "",
                             pattern: str = "", start: int = 0,
                             limit: int = 200, callers: str = "") -> str:
        """只读查赛尔插件源码（限管理员）：按路径读代码，或传 callers 查全仓调用点。

        Args:
            path(string): 相对路径（如 db.py、astrbot_plugin_seer_info/service.py）；传 callers 时可空
            pattern(string): 过滤关键词（命中 def/class 返回整函数）；空则按行区间返回
            start(number): 起始行号（0 起）
            limit(number): 最大行数，默认 200，上限 400
            callers(string): 函数名；填了则全仓查调用点并忽略 path
        """
        if not self._is_admin_sender(event):
            return "源码排查工具仅限管理员使用。"
        if str(callers or "").strip():
            return await asyncio.to_thread(self._find_callers, str(callers).strip())
        return await asyncio.to_thread(
            _svc_read_code_file,
            path,
            os.path.dirname(os.path.abspath(__file__)),
            pattern=pattern,
            start=start,
            limit=limit,
            code_roots=self._CODE_ROOTS,
            code_exts=self._CODE_EXTS,
        )

    def _find_callers(self, fname: str) -> str:
        """扫三个赛尔插件，找谁调用了 fname。"""
        return _svc_find_callers(
            fname,
            os.path.dirname(os.path.abspath(__file__)),
            code_roots=self._CODE_ROOTS,
        )

    @llm_tool(name="seer_gem")
    async def seer_gem(self, event: AstrMessageEvent, keyword: str = "") -> str:
        """查宝石逐级数值（36类/245条，本地库直读）。注：威力宝石加技能威力；真伤宝石全称「真实伤害宝石」。

        Args:
            keyword(string): 留空列目录；填类别或宝石名查逐级数值（如 威力/真实伤害/强能/爆伤）
        """
        _miss = self._db_missing()
        if _miss:
            return _miss
        v = self.kb.gem_view(keyword or "")
        if v.get("error"):
            return f"查宝石失败：{v['error']}"

        if v.get("mode") == "catalog":
            lines = [f"【宝石目录】共 {v['total_categories']} 类 / {v['total_items']} 条"]
            for c in v["catalog"]:
                lines.append(f"- {c['category']}（{c['levels']} 级）：{c['range']}")
            lines.append("")
            lines.append(v.get("hint") or "")
            return "\n".join(lines)

        if not v.get("categories"):
            return v.get("hint") or f"没有匹配「{keyword}」的宝石。"

        lines = [f"【宝石·{v['keyword']}】（匹配 {v['matched']} 类）"]
        for c in v["categories"]:
            lines.append("")
            lines.append(f"◆ {c['category']}")
            for it in c["levels"]:
                lines.append(f"  {it['name']}：{it['info']}")
        if v.get("truncated"):
            lines.append("")
            lines.append("（匹配到多个类别，只显示前 3 类；换个更准的词可以缩小）")
        return "\n".join(lines)

    @llm_tool(name="seer_effect")
    async def seer_effect(self, event: AstrMessageEvent, name: str) -> str:
        """查询专属效果（魂印/技能里出现的名词，如「弥沦之镜」「没夜之月」）及其所属精灵。

        Args:
            name(string): 效果名或关键词
        """
        hits = self.kb.effect_lookup(name)
        # 魂印正文也算「这个效果出现在哪」——像「非真实伤害减少」这类效果
        # 大量散在魂印里，只查专属效果表会漏。
        try:
            soul = self.kb.soulmark_effect_search(name, 4)
        except Exception:
            soul = []
        if not hits and not soul:
            return f"没有查到专属效果「{name}」。可能是新精灵，请向玩家确认后记录。"
        lines = []
        for h in hits[:5]:
            via = f"（表述：{h['via']}）" if h.get("via") else ""
            lines.append(
                f"【{h['effect']}】" + (f"（{h['pet']}）" if h["pet"] else "") + f"{via}：{h['desc']}"
            )
        for s in soul:
            tag = "·觉醒后" if s.get("tier") == "觉醒后" else ""
            via = f"（表述：{s['via']}）" if s.get("via") else ""
            lines.append(f"【魂印·{s['pet']}{tag}】{via}{s['snippet']}")
        if soul:
            lines.append("（以上魂印条目来自 soulmark 表，说明该效果也存在于魂印，不只专属效果。）")
        if any(x.get("via") for x in hits) or any(x.get("via") for x in soul):
            lines.append("（标了「表述：」的条目是同一机制的不同写法，别因为字面不一样就当成不同效果。）")
        return "\n".join(lines)

    @llm_tool(name="seer_term")
    async def seer_term(self, event: AstrMessageEvent, term: str) -> str:
        """查询赛尔号术语/异常状态/机制说明，如「中毒」「锁伤」「免控」。

        Args:
            term(string): 术语关键词
        """
        hits = self.kb.term(term)
        if not hits:
            return f"术语库未收录「{term}」。如果玩家解释了它的机制，用 seer_remember 记下来。"
        return "\n".join(f"【{h['kind']}】{h['name']}：{h['desc']}" for h in hits[:4])

    # ---------------- 工具：属性与伤害 ----------------

    @llm_tool(name="seer_pet_terms")
    async def seer_pet_terms(self, event: AstrMessageEvent, name: str) -> str:
        """列出某只精灵的全部专属名词（专属效果/机制名词）及其解释，含文中提到但库中没定义的。

        Args:
            name(string): 精灵名
        """
        hit = self.kb.term_lookup_any(name)
        if hit:
            lines = [f"【名词·{name}】"]
            for it in hit["items"]:
                who = f"（{it['pet']}）" if it.get("pet") else ""
                lines.append(f"- {it['name']}{who}：{it['desc']}")
            return "\n".join(lines)
        pets = self.kb.find_pets(name)
        if not pets:
            return f"未收录精灵「{name}」。"
        pid, pname = pets[0]
        data = self.kb.pet_terms(pid)
        lines = [f"【{pname}·专属名词】"]
        if data["defined"]:
            for item in data["defined"]:
                lines.append(f"- {item['name']}：{item['desc']}")
        else:
            lines.append("- 库里没有收录这只精灵的专属效果")
        if data["mentioned"]:
            lines.append("文中还提到（库中暂无独立定义）：" + "、".join(x["name"] for x in data["mentioned"]))
        return "\n".join(lines)

    @llm_tool(name="seer_tag")
    async def seer_tag(self, event: AstrMessageEvent, tag: str = "", pet: str = "") -> str:
        """按效果标签反查技能/魂印，或查某精灵的功能覆盖（只填 tag / 只填 pet / 全填均可）。

        Args:
            tag(string): 效果标签（恢复/强化/弱化/先制/免疫异常/固定伤害/百分比伤害/真实伤害/增伤/减伤/穿防/回PP/清PP等）
            pet(string): 精灵名或俗称
        """
        # 三种模式的判定全部来自 tag_view（语义层，和 CLI 共用）
        v = self.kb.tag_view(tag, pet)
        sep = chr(10)

        if v.get("empty_hint"):
            return v["empty_hint"]

        if v["mode"] == "intersect":
            lines = [f"{r['kind']}｜{r['name']}" for r in v["rows"]]
            return f"【{v['pname']}·{v['tag']}】共 {len(lines)} 条：" + sep + sep.join(lines)

        if v["mode"] == "coverage":
            cov = v["coverage"] or {}
            lines = [f"【{v['pname']}（#{v['pid']}）·功能覆盖】"]
            if cov.get("skills"):
                lines.append("〔技能〕")
                for t, names in sorted(cov["skills"].items(), key=lambda x: -len(x[1])):
                    uniq = list(dict.fromkeys(n for n in names if n))
                    lines.append(f"- {t} ×{len(uniq)}：{'、'.join(uniq[:6])}")
            if cov.get("soulmarks"):
                lines.append("〔魂印〕")
                for t, names in cov["soulmarks"].items():
                    lines.append(f"- {t}：{'、'.join(names)}")
            if v["missing"]:
                lines.append(f"〔空白·完全没有〕{'、'.join(v['missing'])}")
            lines.append("说明：空白项＝该精灵技能池与魂印都没有这个功能，是它的定位短板。")
            return sep.join(lines)

        # reverse
        lines = [f"{'技能' if r.get('kind') == 'skill' else '魂印'}｜{r.get('name')}"
                 for r in v["rows"]]
        return f"【标签·{v['tag']}】共 {v['total']} 条，示例：" + sep + sep.join(lines)


    def _pool_group_text(self, group: list[dict], version: str = "") -> str:
        """成组的几个池 → 一段文字。**实现只有一份**，在 `render_pool_card.format_pool_group`。

        ★ 放渲染模块的原因：main 依赖 `astrbot.api`，单测 import 不进来；
          纯排版逻辑搁那边才能被测试直接钉住（`tests/test_pool_group.py`）。
        """
        from .render_pool_card import format_pool_group
        return format_pool_group(group, version)

    @llm_tool(name="seer_pool")
    async def seer_pool(self, event: AstrMessageEvent, pool: str = "", pet: str = "") -> str:
        """查询巅峰池：某池子有哪些精灵，或某精灵进了哪些池。

        Args:
            pool(string): 池子。可填「竞技」（= 限0/限2/限3 三档，会分档列出）、
                「大师」（= 大师竞技点 5 档全列）、「专家」，
                或具体的「35」「限2」「限3」「0费」
            pet(string): 精灵名，查它在哪些池
        """
        _miss = self._db_missing()
        if _miss:
            return _miss
        # 三种模式的判定都来自 pool_view（语义层，和 CLI 共用）
        v = self.kb.pool_view(pool, pet)
        sep = chr(10)
        if v.get("empty_hint"):
            return v["empty_hint"]

        if v["mode"] == "pet":
            return sep.join(
                f"{p['label']}（{len(p['pets'])} 只，截止 {p['deadline'] or '未标注'}）"
                for p in v["hits"]
            )
        if v["mode"] == "list":
            _ver = v.get("version") or ""
            _head = f"【巅峰池】数据版本 {_ver}" + sep if _ver else "【巅峰池】" + sep
            return _head + sep.join(
                f"- {p['label']}：{len(p['pets'])} 只（档期 {p['deadline'] or '未标注'}）"
                for p in v["pools"]
            )
        # ★ 2026-12-12：成组说法（「竞技」= ban_0/ban_2/ban_3）。
        #   原来这里直接走 pool_match，模糊匹配把「竞技」命到 label
        #   「大师竞技点 35 点」上 → 返回 cost_35，与出图口径（arena）相反。
        if v["mode"] == "match_group":
            return self._pool_group_text(v.get("group") or [], v.get("version") or "")
        mp = v["matched"]
        # 2026-11-14：带上真实数据版本。模型以前在档期为空时会自己编「10-30 那期」，
        # 而 pvp.db 的 ban_* 档期字段本来就是空的。给死数据源，它就不能瞎猜。
        ver = v.get("version") or ""
        tail = f"{sep}（数据版本 {ver}）" if ver else f"{sep}（数据源未标注版本）"
        return f"【{mp['label']}】{len(mp['pets'])} 只" + sep + "、".join(mp["pets"]) + tail


    @llm_tool(name="seer_doc")
    async def seer_doc(self, event: AstrMessageEvent, keyword: str) -> str:
        """检索机制专栏原文（赛学系列机制 + 单只精灵魂印解析）。

        Args:
            keyword(string): 机制关键词（免死/伤害流程/抗性概率/连击）或精灵名
        """
        concepts = self.kb.doc_concepts_search(keyword, 3)
        rules = self.kb.doc_rules_search(keyword, 5)
        rows = self.kb.doc_search(keyword, 2)
        if not concepts and not rules and not rows:
            return f"专栏里没搜到「{keyword}」。"
        lines = [f"【专栏·{keyword}】"]
        if concepts:
            lines.append("〔概念〕")
            for c in concepts:
                lines.append(f"- {c['term']}：{c['definition']}（据{c['title']}）")
        if rules:
            lines.append("〔判定〕")
            for r in rules:
                lines.append(f"- 条件：{r['condition']}\n  结论：{r['conclusion']}（据{r['title']}）")
        if rows:
            lines.append("〔原文〕")
            for r in rows:
                lines.append(f"- 《{r['title']}》{r['snippet'][:140].strip()}")
        return "\n".join(lines)

    @llm_tool(name="seer_status")
    async def seer_status(self, event: AstrMessageEvent, category: str = "") -> str:
        """列出异常状态及其分类与效果。可按「控制类 / 弱化类 / 附属类」筛选。

        Args:
            category(string): 留空=全部；可填「控制」「弱化」「附属」
        """
        _miss = self._db_missing()
        if _miss:
            return _miss
        items = self.kb.status_list(category)
        if not items:
            return f"没有匹配「{category}」的异常状态。可填：控制 / 弱化 / 附属。"
        lines = [
            (f"{x['category']}｜{x['name']}" + (f"｜抗性{x['resist']}" if x.get('resist') else "")
             + f"：{x['desc']}")
            for x in items
        ]
        head = f"【异常状态·{category or '全部'}】共 {len(items)} 条\n"
        return head + "\n".join(lines[:20]) + ("\n…（仅列前 20 条）" if len(lines) > 20 else "")

    @llm_tool(name="seer_type_chart")
    async def seer_type_chart(self, event: AstrMessageEvent, attack_type: str, defend_type: str) -> str:
        """查询属性克制倍率。

        Args:
            attack_type(string): 攻击方属性，如「火」
            defend_type(string): 防守方属性，支持双属性，如「草/冰」
        """
        # 倍率、拆解、合成规则、缺失警告全部来自 type_view（语义层，和 CLI 共用）
        v = self.kb.type_view(attack_type, defend_type)
        if v.get("error") or not v["atk"] or not v["dfd"]:
            names = "、".join((v.get("available") or self.kb.type_names())[:30])
            return f"【属性克制·用法提示】{v.get('error') or '属性名解析失败'}。可用属性：{names}"
        if v["mult"] is None:
            names = "、".join(self.kb.type_names()[:30])
            return f"没查到 {attack_type}→{defend_type} 的克制关系。可用属性：{names}"

        sep = chr(10)
        lines = [f"{'/'.join(v['atk'])} → {'/'.join(v['dfd'])}：×{v['mult']}（{v['feel']}）"]
        if v.get("missing_hint"):
            lines.append(v["missing_hint"])
        pairs = v.get("pairs") or []
        if len(pairs) > 1:
            lines.append("拆解：" + "｜".join(f"{a}→{dd} ×{m}" for a, dd, m in pairs))
        if v.get("rule_hint"):
            lines.append("合成规则：" + v["rule_hint"])
        return sep.join(lines)


    @llm_tool(name="seer_build")
    async def seer_build(
        self,
        event: AstrMessageEvent,
        name: str,
        preset: str = "",
        vs: str = "",
        talent: int = 31,
        nature: str = "",
        suit: str = "",
        title: str = "",
        eye: str = "",
        team_skip: str = "",
    ) -> str:
        """一键配装+面板（一次给全种族/刻印/学习力/性格/套装/加成前后/六项和/魂印派生）。问「面板多少/怎么配」优先调此工具；非标准单点核算才用 seer_stat。

        Args:
            name(string): 精灵名
            preset(string): 爆攻/爆体/爆盾/高速/双刃；留空自动（专属配装优先）；传「按XX/强制XX」可覆写专属
            vs(string): 对线特化：空=通用 / phys=抗物 / spec=抗特
            talent(number): 天赋，满个体 31
            nature(string): 性格，空则按流派自动选
            suit(string): 套装简称（晨曦/圣芒/裁决）
            title(string): 称号名（如 神话）
            eye(string): 目镜名（如 漫游者-AH）
            team_skip(string): 战队不点项（攻击/特攻等），空则自动推断
        """
        _miss = self._db_missing()
        if _miss:
            return _miss
        # ★ 2026-11-18：战队跳过留空时按定位自动推断。
        #   config_card 早就有这段（main.py:4135-4140），seer_build 没有 ——
        #   结果同一只精灵两个工具算出来的攻击差 15（战队攻击加成）。
        #   圣灵谱尼实测：build 285 / config_card 270。
        #   坑 25 的老毛病：同一件事两个入口，一个有一个没有。
        if not team_skip:
            try:
                _auto_skip = self.kb.suggest_team_skip(name, nature, "")
            except Exception:  # noqa: BLE001
                _auto_skip = ""
            if _auto_skip:
                team_skip = _auto_skip

        v = self.kb.build_view(
            name, preset, vs=vs, talent=talent, nature=nature,
            suit=suit, title=title, eye=eye, team_skip=team_skip,
        )
        if not v["found"]:
            return v.get("empty_hint") or f"配装失败：{name}"

        sep = chr(10)
        lines = []
        head = f"【{v['name']}】#{v['pid']}·{v.get('preset') or '自动'}"
        if vs:
            lines.append(head + f"·对线抗{'物理' if vs == 'phys' else '特殊'}")
        else:
            lines.append(head)
        _dir = str(v['dir_cn'] or "")
        if len(_dir) > 40:
            _dir = _dir[:40] + "…"     # pet_build 的 note 会整段塞进来，太长了
        lines.append(
            f"种族 攻{v['atk_base']} / 特攻{v['spa_base']} → 自动判为 {_dir}"
        )
        st = v.get("stat") or {}
        _rows = st.get("rows") or []

        # ★ 2026-11-17：从「只给最终面板」改成「一屏给全」。
        #   bot 抱怨过一次问答要 stat+build+mint 三次往返，而这三样的数据
        #   build_view 本来就已经全算出来了（rows 里 value 是加成前、final 是加成后）。
        if _rows:
            _base_sum = sum(r["base"] for r in _rows)
            lines.append("种族　" + "  ".join(f"{r['cn']}{r['base']}" for r in _rows)
                         + f"（合计 {_base_sum}）")
        lines.append("刻印　" + " + ".join(v["mints"]))
        if v.get("suit") or v.get("title") or v.get("eye"):
            lines.append("装备　" + " ｜ ".join(
                x for x in (v.get("suit"), v.get("title"), v.get("eye")) if x))
        elif st.get("overlay_hint"):
            # 通用分支不填 suit/title/eye，但面板里套了默认三件套 —— 用 stat 的提示兜底
            lines.append("装备　" + str(st["overlay_hint"]).replace("；", " ｜ "))
        lines.append(f"性格　{v['nature'] or '—'}")
        if v.get("ev_note"):
            lines.append(v["ev_note"])
        # ★ 2026-11-17：显式方向覆盖了专属配装时要提示 —— 不然群友会拿错数当权威。
        # ★ 2026-11-17（bot 私聊指出）：两套并存时**两边都要提**，并给六项和差值。
        #   原来只在「显式方向压过专属」时提一句，不传方向就闷着 ——
        #   bot 21:03 因此以为数值漂了（4537 vs 4582）。
        _ov = v.get("own_override") or {}
        _cur_total = (st.get("total") or 0) if _rows else 0
        _eq_kw = dict(talent=talent, nature=nature, suit=suit, title=title,
                      eye=eye, team_skip=team_skip)
        if _ov.get("mints"):
            # 显式方向 → 另算一次「专属那套」
            try:
                _alt = self.kb.build_view(name, **_eq_kw)
                _alt_total = int((_alt.get("stat") or {}).get("total") or 0)
            except Exception:  # noqa: BLE001
                _alt_total = 0
            _gap = (f"，六项和 {_alt_total}（比上面少 {_cur_total - _alt_total}）"
                    if _alt_total else "")
            lines.append(
                "※ pet_build 里另有手工调过的专属配装："
                + " + ".join(_ov["mints"])
                + (f"（玩法 {_ov['soulmod']}）" if _ov.get("soulmod") else "")
                + _gap
                + "—— 上面是按你要的方向重挑的；要看专属那套就别传 preset"
            )
        elif v.get("preset") == "专属":
            # 走的是专属 → 反算一次「爆体预设」作对照
            # ★ 2026-11-25：build_view 现在把「爆体」当默认值、不再压专属，
            #   这里要**强制**走预设表，否则反算回来的还是专属本身（差值恒为 0）。
            try:
                _alt = self.kb.build_view(name, "爆体", force_preset=True, **_eq_kw)
                _alt_total = int((_alt.get("stat") or {}).get("total") or 0)
            except Exception:  # noqa: BLE001
                _alt_total = 0
            if _alt_total:
                lines.append(
                    "※ 上面用的是 pet_build 里手工调过的专属配装；"
                    f"对照：按预设「爆体」是 {_alt_total}"
                f"（比这套{_alt_total - _cur_total:+d}；差值口径＝预设 − 当前这套）"
                    "—— 想看通用预设那套，说「**按爆体**出」我就强制走预设表"
                )
        # 来源：专属配装还是预设表 —— 不写清的话，群友会以为是通用推荐
        if v.get("style") == "own" or v.get("preset") == "专属":
            lines.append("来源　pet_build 里手工调过的专属配装")
        else:
            lines.append(f"来源　预设表「{v.get('preset') or '爆体'}」＋按流派挑物攻/特攻版")

        if _rows:
            _pre = sum(int(r["value"]) for r in _rows)
            lines.append("")
            lines.append("加成前　" + "  ".join(f"{r['cn']}{r['value']}" for r in _rows)
                         + f"　六项和 {_pre}")
            lines.append("加成后　" + "  ".join(f"{r['cn']}{r['final']}" for r in _rows)
                         + f"　六项和 {st.get('total') or 0}")
            _plus = " ＋ 魂印派生" if st.get("soulmod_notes") else ""
            lines.append("　　　　（加成 ＝ 刻印 ＋ 套装/称号/目镜 ＋ 战队年费"
                         f" ＋ 体力药剂{_plus}）")
            # ★ 2026-11-17：面板里已经含魂印派生（和配置图同一套），必须说明，
            #   否则群友拿这个数和别处对不上，会以为是算错了。
            if st.get("soulmod_notes"):
                lines.append("魂印派生　" + "；".join(
                    x.replace("__CONT__", "") for x in st["soulmod_notes"]))
            if st.get("missing_mints"):
                lines.append("  ⚠ 未找到的刻印：" + "、".join(st["missing_mints"]))
            # ★ 2026-11-17：overlay_hint 别在这里再印一遍 ——
            #   上面「装备」那行已经读的是同一个字段（bot 报的重复）。
        lines.append("")
        lines.append("（同系列最多装 2 个，所以「该维度最高×2 + 另一系列一个」）")
        return sep.join(lines)

    @llm_tool(name="seer_mint")
    async def seer_mint(
        self,
        event: AstrMessageEvent,
        name: str,
        preset: str = "",
    ) -> str:
        """推荐精灵三刻印方案（同系列≤2）。要连面板一起看请改用 seer_build。

        Args:
            name(string): 精灵名
            preset(string): 爆攻/爆体/爆盾/高速/双刃；留空优先专属配装，传「按XX/强制XX」强制走预设
        """
        _miss = self._db_missing()
        if _miss:
            return _miss
        v = self.kb.mint_view(name, preset)
        if not v["found"]:
            return v.get("empty_hint") or f"找不到精灵：{name}"
        sep = chr(10)
        # ★ 2026-11-17：把「这份推荐从哪来」写出来。
        #   之前 bot 报「五只都对」，但 note 里一次都没有【专属配装】字样 ——
        #   两条结论自相矛盾。带上来源就不可能再糊弄：专属配装/预设表一眼可辨。
        _src = ("来源：pet_build 专属配装（手工调过，优先于预设）"
                if v.get("from_build")
                else f"来源：预设表「{v.get('preset') or '爆体'}」")
        lines = [
            f"【{v['name']}】#{v['pid']} 刻印推荐",
            v["note"],
            _src,
            "",
            "方案：" + " / ".join(v["mints"]),
        ]
        return sep.join(lines)

    def _solve_ev_targets(self, name: str, spec: str, *, nature="", mints=None,
                               suit="", title="", eye="", team_skip="", talent=31,
                               hpup=20) -> dict:
        """把「atk=max, sp_def=430, hp=1040, rest=spd」反推成学习力字符串。

        ★ 硬约束（绝不突破）：
          · 单项 <= 252（游戏上限 255，但 252//4 == 255//4，多刷无效）
          · 总和 <= 510
          · 目标不可达时**不硬凑**，按顺序尽量满足，并明确告诉调用方「刷满也就 X」

        处理顺序：先 max（固定 252），再按声明顺序解目标值，最后 rest 收尾。
        """
        return solve_ev_targets(
            self.kb, name, spec, nature=nature, mints=mints, suit=suit,
            title=title, eye=eye, team_skip=team_skip, talent=talent, hpup=hpup,
        )

    # ★ 2026-11-25 鱼片：**不要在工具里替 bot 判断"该发投稿还是自己算"**。
    #   判据放到消息层（见注入区的【配置：先看投稿】）：
    #   群友说了「生成 / 算一张」→ 调 seer_config_card 自己算；
    #   只是问「XX 怎么配」→ 先调 seer_player_config 看群友投稿（那个工具本来就有）。
    #   工具只管自己的事，选择权在 bot。

    @llm_tool(name="seer_config_card")
    async def seer_config_card(
        self,
        event: AstrMessageEvent,
        name: str,
        preset: str = "",
        nature: str = "",
        ev: str = "",
        mints: str = "",
        gems: str = "",
        suit: str = "",
        title: str = "",
        eye: str = "",
        team_skip: str = "",
        soulmod: str = "",
        talent: int = 31,
        hpup: int = 20,
    ) -> str:
        """按刻印现算一张数值面板图（1040×760 信息图，非绘画、非群友投稿截图）。

        分工：问「怎么配/有没有配置图/抄作业」先调 seer_player_config 查投稿（有投稿发清单，勿再现算）；
        明确说「生成/算一张/按这刻印算」或无投稿时用本工具；只看六项数值用 seer_stat。
        仅 name 必填，其余留空自动推断；刻印错名会报错不出图，系列名会自动推理补全。

        Args:
            name(string): 精灵名
            preset(string): 爆攻/爆体/爆盾/高速/双刃；留空优先专属，传「按XX/强制XX」强制走预设
            nature(string): 性格，空则按流派自动选
            ev(string): 学习力点数 "atk=254,hp=252,spd=4" 或目标面板反推 "atk=max,sp_def=430,hp=1040,rest=spd"
            mints(string): 最多3个刻印，逗号分隔，支持简称/系列名（九天攻/圣战体/v8）
            gems(string): 与 mints 位置对应的宝石，如 "威力宝石Lv7@技能名"（@后是技能名，空位留空）
            suit(string): 套装简称（晨曦/圣芒/裁决）
            title(string): 称号名
            eye(string): 目镜名
            team_skip(string): 战队不点项（如 特攻）
            soulmod(string): 魂印派生：留空自动识别；可传 体力20 / 双攻差5 / 均分 / 双防15 / 无
            talent(number): 天赋，满个体 31
            hpup(number): 体力上限药剂（0~20）
        """
        _miss = self._db_missing()
        if _miss:
            return _miss
        prep = prepare_config_card(
            self.kb,
            name=name, preset=preset, nature=nature, ev=ev, mints=mints,
            gems=gems, suit=suit, title=title, eye=eye, team_skip=team_skip,
            soulmod=soulmod, talent=talent, hpup=hpup,
        )
        if not prep.get("ok"):
            return prep.get("error") or f"配置图计算失败：{name}"
        view = prep["view"]
        self._ensure_icon_root()
        try:
            from .render_card import render_config_card
            data = await render_config_card(view)
        except Exception as exc:
            return f"配置图渲染失败：{exc}"
        import tempfile
        fd, path = tempfile.mkstemp(prefix="seer_config_", suffix=".png")
        os.close(fd)
        with open(path, "wb") as f:
            f.write(data)
        _sent = await self._send_image(event, path, "配置图")
        try:
            os.unlink(path)
        except OSError:
            pass
        try:
            _key = str(getattr(event, "unified_msg_origin", "") or "default")
            self._config_cache[_key] = prep["cache"]
            self.kb.kv_set("config_cache", _key, prep["cache"])
        except Exception:
            pass
        return format_config_card_reply(prep, _sent)

    @llm_tool(name="seer_config_tweak")
    async def seer_config_tweak(
        self,
        event: AstrMessageEvent,
        changes: str,
        name: str = "",
    ) -> str:
        """在上一次生成的配置图基础上微调数值并重新出图。

        changes 逗号分隔支持：ev:spd=max / 目标面板 hp=1100 / mint1=九天攻 / gem1=威力宝石Lv8@本精灵技能（gem2=清空）/ nature=开朗 / suit=裁决 / title= / eye= / soulmod=均分。

        Args:
            changes(string): 修改项，如 "ev:spd=max,hp=1100,mint2=九天攻"
            name(string): 精灵名，留空沿用上次
        """
        _miss = self._db_missing()
        if _miss:
            return _miss
        _key = str(getattr(event, "unified_msg_origin", "") or "default")
        base = self._config_cache.get(_key)
        if not base:
            try:
                base = self.kb.kv_get("config_cache", _key)
                if base:
                    self._config_cache[_key] = base
            except Exception:
                base = None
        if not base:
            return "没有上一张配置图可以改。先让我生成一张（seer_config_card），再说要改哪项。"
        res = apply_config_tweak(self.kb, base, changes, name=name)
        if not res.get("ok"):
            return res.get("error") or "改完之后算不出来了"
        self._ensure_icon_root()
        try:
            from .render_card import render_config_card
            data = await render_config_card(res["view"])
        except Exception as exc:
            return f"配置图渲染失败：{exc}"
        import tempfile
        fd, path = tempfile.mkstemp(prefix="seer_config_", suffix=".png")
        os.close(fd)
        with open(path, "wb") as f:
            f.write(data)
        _sent = await self._send_image(event, path, "配置图")
        try:
            os.unlink(path)
        except OSError:
            pass
        self._config_cache[_key] = res["cache"]
        try:
            self.kb.kv_set("config_cache", _key, res["cache"])
        except Exception:
            pass
        return format_config_tweak_reply(res, _sent)

    @llm_tool(name="seer_stat")
    async def seer_stat(
        self,
        event: AstrMessageEvent,
        name: str,
        talent: int = 31,
        nature: str = "",
        ev: str = "0",
        mints: str = "",
        suit: str = "",
        title: str = "",
        eye: str = "", hpup: int = 20, soulmod: str = "") -> str:
        """按指定配装单点核算满级六项面板（含魂印派生）。常规问「面板多少」优先用 seer_build。

        Args:
            name(string): 精灵名
            talent(number): 天赋，满个体 31
            nature(string): 性格，空则按流派选
            ev(string): 学习力，整数同刷或 "atk=254,hp=148,spd=76"
            mints(string): 最多3个刻印，逗号分隔，支持简称
            suit(string): 套装简称
            title(string): 称号名
            eye(string): 目镜名
            hpup(number): 体力上限药剂（0~20），默认 20
            soulmod(string): 魂印派生；留空自动识别，传「无」算裸面板，或传 均分/体力20/双攻差5/双防15
        """
        _miss = self._db_missing()
        if _miss:
            return _miss
        mint_list = [x.strip() for x in str(mints or "").replace("，", ",").split(",") if x.strip()]
        v = self.kb.stat_view(
            name, talent=talent, nature=nature, ev=ev,
            mints=mint_list, suit=suit, title=title, eye=eye,
            hpup=int(hpup or 0),
            # 留空 → None = 自动按该精灵魂印判；「无」→ 裸面板
            soulmod=str(soulmod).strip() if str(soulmod or "").strip() else None,
        )
        if not v["found"]:
            return v.get("empty_hint") or f"找不到精灵：{name}"

        sep = chr(10)
        lines = []
        head = f"【{v['name']}】#{v['pid']}"
        if nature:
            head += f"｜{nature}性格"
        head += f"｜天赋{talent}"
        lines.append(head)
        if v.get("mint_names"):
            lines.append("刻印：" + " / ".join(v["mint_names"]))
        if v.get("missing_mints"):
            lines.append("⚠ 未找到的刻印：" + "、".join(v["missing_mints"]))
        if v.get("overlay_hint"):
            lines.append(v["overlay_hint"])

        lines.append("")
        for r in v["rows"]:
            seg = f"{r['cn']} {r['value']}"
            if r["mint"]:
                seg += f" +刻印{r['mint']}"
            if r["overlay"]:
                seg += f" +其他{r['overlay']}"
            if r.get("flat"):
                seg += f" +战队年费{r['flat']}"
            if r["mint"] or r["overlay"] or r.get("flat"):
                seg += f" = {r['final']}"
            lines.append(f"- {seg}")
        if v.get("soulmod_notes"):
            lines.append("魂印派生：" + "；".join(
                x.replace("__CONT__", "") for x in v["soulmod_notes"]))
        if v.get("total"):
            lines.append(f"六项和：{v['total']}")
        _flat_note = "已含战队+年费" if v.get("flat_total") else "不含战队/年费"
        lines.append(f"（口径：体力=种族×2+学习力÷4+个体+110；其余=(种族×2+学习力÷4+个体+5)×性格；{_flat_note}）")
        return sep.join(lines)

    @llm_tool(name="seer_pct")
    async def seer_pct(self, event: AstrMessageEvent,
                       target_max_hp: int,
                       ratio: str = "1/3",
                       segments: int = 1,
                       resist: int = 35,
                       kind: str = "pct",
                       caster_cur_hp: int = 0,
                       caster_max_hp: int = 0) -> str:
        """算百分比伤害/吸取/固伤/真伤实扣值（内置对手最大体力、两步 floor、满抗 35%、吸取半血翻倍、真伤无视抗性口径）。一刀红伤用 seer_damage。

        Args:
            target_max_hp(number): 对手最大体力
            ratio(string): 比例（"1/3"/"33%"/"0.33"）；kind="true" 时填点数
            segments(number): 段数，默认 1
            resist(number): 抗性百分比，满抗 35（真伤忽略）
            kind(string): pct(默认) / drain(吸取) / fixed(固伤) / true(真伤)
            caster_cur_hp(number): 仅 drain 用，施法者当前体力（判半血×2）
            caster_max_hp(number): 仅 drain 用，施法者最大体力
        """
        r = self.kb.pct_calc(
            target_max_hp, ratio=ratio, segments=segments, resist=resist,
            kind=kind, caster_cur_hp=caster_cur_hp, caster_max_hp=caster_max_hp,
        )
        if not r.get("ok"):
            return r.get("error") or "算不出来，检查参数"

        sep = chr(10)
        kd = r["kind"]
        label = {"pct": "百分比伤害", "drain": "吸取", "fixed": "固定伤害",
                 "true": "真实伤害"}.get(kd, "百分比伤害")
        lines = [f"【{label}】按对手最大体力 {r['target_max_hp']}"]
        if kd != "true":
            lines.append(f"  基数：对手【最大】体力 {r['target_max_hp']}"
                         f"（跟对手当前剩多少血无关）")

        if kd == "true":
            lines.append(f"  {r['amount']} 点（真伤不吃抗性）")
            if r["segments"] > 1:
                lines.append(f"  {r['segments']} 段：{r['total_dealt']}")
        else:
            det = r.get("detail") or []
            if len(det) > 1:
                # ★ 多段必须逐段过抗，把每段都摊开（不然看不出是不是合并算了）
                for i, d in enumerate(det, 1):
                    lines.append(
                        f"  第{i}段：{d['raw']} → 取整 {d['amount']} → "
                        f"扣抗 {d['resist_cut']} → 实扣 {d['actual']}"
                    )
                lines.append(f"  合计：{r['total_dealt']}（逐段过抗，不是合并后过一次）")
            else:
                lines.append(f"  原始 {r['raw']} → 取整 {r['amount']}")
                lines.append(
                    f"  过抗 {r['resist']}%：{r['amount']} − floor({r['amount']}×{r['resist']}%)"
                    f" = {r['amount']} − {r['resist_cut']} = {r['per_segment']}"
                )
                lines.append(f"  实扣：{r['total_dealt']}")
        if kd == "drain":
            # ★ 2026-11-10：扣对手过抗，自己回血**不过抗**（取吸取的量本身）
            lines.append(f"  自己回血：{r['healed']}"
                         + ("（取吸取的量，不过抗）" if r["healed"] != r["total_dealt"] else ""))
        if r.get("note"):
            lines.append(f"  （{r['note']}）")
        return sep.join(lines)

    @llm_tool(name="seer_speed")
    async def seer_speed(self, event: AstrMessageEvent,
                         left_name: str = "左方", left_spd: int = 0,
                         left_pri: int = 0, left_must_first: bool = False,
                         right_name: str = "右方", right_spd: int = 0,
                         right_pri: int = 0, right_must_first: bool = False,
                         left_rank: int = 0, right_rank: int = 0,
                         tie_winner: str = "",
                         left_move: str = "", right_move: str = "") -> str:
        """判定本回合先后手：必先等级(1最高~11最低) > 必先 > 先制等级(技能+Buff) > 速度。

        每回合重调；内置必先表自动按名字/技能查 rank；同级房主（血条带小旗）先手；嗑药/切换不触发必先。

        Args:
            left_name(string): 左方精灵名（用于查必先表）
            left_spd(number): 左方当前速度面板
            left_pri(number): 左方当前先制等级（技能+Buff，可负）
            left_must_first(boolean): 左方是否必先（未知等级时用）
            right_name(string): 右方精灵名
            right_spd(number): 右方当前速度面板
            right_pri(number): 右方当前先制等级（含 Buff）
            right_must_first(boolean): 右方是否必先
            left_rank(number): 左方必先等级 1~11，0=自动查表
            right_rank(number): 右方必先等级 1~11，0=自动查表
            tie_winner(string): 同级房主："left" / "right"，未知留空
            left_move(string): 左方技能名（可选，提准查表）
            right_move(string): 右方技能名（可选）
        """
        # ★ 2026-11-10（鱼片指出）：不让模型在「查 rank → 传 rank」之间搬数字。
        #   名字或技能名进来，等级在这里自己解析；显式 rank 仍然优先。
        lres = self.kb.first_move_resolve(left_name, left_move, left_rank)
        rres = self.kb.first_move_resolve(right_name, right_move, right_rank)
        r = self.kb.speed_order(
            left_name=left_name, left_spd=left_spd, left_pri=left_pri,
            left_must_first=left_must_first,
            right_name=right_name, right_spd=right_spd, right_pri=right_pri,
            right_must_first=right_must_first,
            left_rank=lres["rank"], right_rank=rres["rank"], tie_winner=tie_winner,
        )
        sep = chr(10)
        L, R = r["left"], r["right"]
        lines = ["【先手判定】必先等级 > 必先 > 先制等级 > 速度"]
        for side, res in ((L, lres), (R, rres)):
            if side.get("rank"):
                extra = f"（必先 rank {side['rank']}｜{res['hint']}）"
            elif side["must_first"]:
                extra = "（有必先但等级未收录 → 按最低档处理）"
            else:
                extra = ""
            lines.append(
                f"  {side['name']}：速度 {side['spd']}，先制等级 {side['pri']:+d}{extra}")
        who = {"left": L["name"], "right": R["name"], "random": "随机"}[r["first"]]
        lines.append(f"  → **{who} 先手**（{r['layer']}层）")
        lines.append(f"  依据：{r['reason']}")
        if r["layer"] == "先制":
            lines.append("  （先制等级每回合要重算；Buff 只管「下N回合」）")
        elif r["layer"] == "必先同级":
            if r.get("tie_specified"):
                lines.append("  （房主已在参数里指定；房主换到另一边，先手方就换人）")
            else:
                lines.append("  ⚠ 你没说谁是房主。规则③是「同级必先由【房主】先手」，")
                lines.append("    上面是按「左方=房主」暂判的 —— 房主在右边的话先手方就换成对方。")
                lines.append("    请确认房主在哪一侧（tie_winner 填 left / right）。")
                lines.append("    （识别房主：血条上带【小旗子】的一方 —— 2026-11 上旬 UI 更新后）")
        elif r["layer"] == "必先等级":
            lines.append("  （必先 rank 1 最高、11 最低；等级表见 kb.first_move_rank）")
        # 查不到等级、但调用方明确说有必先 → 说清楚是按最低档处理的
        missing = []
        if left_must_first and lres["rank"] == 0:
            missing.append(left_name)
        if right_must_first and rres["rank"] == 0:
            missing.append(right_name)
        if missing:
            lines.append(f"  ⚠ 必先等级表里没有「{'」「'.join(missing)}」，"
                         f"已按最低档（rank 99）处理；知道准确等级请告诉我补录")
        return sep.join(lines)

    @llm_tool(name="seer_first_move")
    async def seer_first_move(self, event: AstrMessageEvent, keyword: str = "") -> str:
        """查「必定先手」11 级优先级表（rank 1 最高，11 最低）及必先规则。比两只必先谁快必查此表。

        Args:
            keyword(string): 精灵名/外号/技能名/关键词；留空列全表与规则
        """
        v = self.kb.first_move_lookup(keyword or "")
        pv = self.kb.first_move_of_pet(keyword or "") if (keyword or "").strip() else \
            {"ok": False, "items": [], "pet": ""}
        sep = chr(10)
        kw = keyword or ""
        if not v["items"] and not pv.get("items"):
            lines = [f"必先表里没有匹配「{kw}」的条目。"]
            lines.append("  （表是人工整理的已知清单，查不到≠这技能没有必先，"
                         "请按原文判断后告诉我补录）")
            return sep.join(lines)

        out = []
        if v["items"]:
            head = ("【必先等级表】rank 1 最高、11 最低；数字越小越优先"
                    + (f"｜关键词「{kw}」命中 {len(v['items'])} 条" if kw else
                       f"｜共 {len(v['items'])} 条"))
            if v.get("resolved") and v["resolved"] != kw:
                head += f"（「{kw}」按外号解析为 {v['resolved']}）"
            out += [head, ""]
            for it in v["items"]:
                eid = f"｜模板 {it['effect_id']}" if it.get("effect_id") else "｜（魂印/特性，无模板）"
                out.append(f"  rank {it['rank']:<2} {it['pet']}·{it['move']}"
                           f"｜{it['kind']}必先｜{it['scope']}{eid}")
                if it.get("note"):
                    out.append(f"        ⚠ {it['note']}")
                out.append(f"        {it['desc']}")
            out.append("")

        # 这只精灵自己有哪些必先技能（含表里没收录、但复用了同模板的技能）
        if pv.get("items"):
            out.append(f"【{pv['pet']} 的必先技能】")
            for it in pv["items"]:
                if it["via"] == "template":
                    out.append(f"  {it['move']}｜rank {it['rank']}（{it['kind']}必先）"
                               f"｜模板 {it['effect_id']} 与表内同代码，等级直接继承")
                else:
                    out.append(f"  {it['move']}｜判定为必先，但等级未收录"
                               f"（模板 {it['effect_id']}）——知道等级告诉我补录")
            out.append("")
            out.append("→ 本回合用哪一招就把它传进 seer_speed 的 left_move / right_move，"
                       "等级会自动对上。")

        if v["items"] and v["rules"]:
            out.append("【规则】")
            for i, rr in enumerate(v["rules"], 1):
                out.append(f"  {i}. {rr}")
        return sep.join(out)

    @llm_tool(name="seer_damage")
    async def seer_damage(
        self,
        event: AstrMessageEvent,
        power: int = 0,
        atk: int = 0,
        defense: int = 0,
        level: int = 100,
        attack_type: str = "",
        defend_type: str = "",
        type_mult: float = 0.0,
        type_mult_cap: float = 0.0,
        # ★ 2026-11-20：默认按本系 1.5（鱼片：没说就默认按本系）。
        #   不是本系的技能要**显式**传 stab=1.0。
        stab: float = 1.5,
        crit: float = 1.0,
        other: float = 1.0,
        random: str = "range",
        power_boost: float = 0.0,
        power_flat: float = 0.0,
        variable_power: bool = False,
        general_add: float = 0.0,
        extra_add: str = "",
        general_reduce: float = 0.0,
        extra_reduce: str = "",
        resist: str = "full",
        flat: str = "",
        percent: str = "",
        true_damage: float = 0.0,
        attr_damage: float = 0.0,
        attr_type: str = "",
        atk_stage: int = 0,
        defense_stage: int = 0,
        power_span: str = "",
        hits: str = "1",
        target_hp: float = 0.0,
    ) -> str:
        """估算单次攻击红伤/粉伤/真伤并拆解乘区。general_* 同类相加；extra_* 多个连乘（坚硬走 extra_reduce）。

        Args:
            power(number): 技能面板威力
            atk(number): 攻/特攻面板
            defense(number): 防/特防面板
            level(number): 攻击方等级（默认 100）
            attack_type(string): 技能属性（支持双属性如 战斗/龙）
            defend_type(string): 防守属性（如 草/冰）
            type_mult(number): 克制倍率，0 且给了属性时自动算
            type_mult_cap(number): 克制倍率上限，0=不封顶
            stab(number): 本系加成，默认 1.5；非本系传 1.0
            crit(number): 暴击 2.0，不暴击 1.0
            other(number): 其他乘算修正
            random(string): 浮动 'range'/'min'/'max'/'avg' 或 217~255 整数档
            power_boost(number): 威力百分比加成
            power_flat(number): 威力固定加成（威力宝石 Lv1~10=1/4/7/10/14/17/20/24/27/30）
            variable_power(boolean): 变威力技能时传 true（忽略 power_boost/power_flat）
            general_add(number): 通用增伤（同类相加，强能/绝命/爆伤走这里）
            extra_add(string): 额外增伤，逗号分隔连乘（如 "0.2,1.0"）
            general_reduce(number): 通用减伤（同类相加）
            extra_reduce(string): 额外减伤，逗号分隔连乘（坚硬走这里）
            resist(string): 抗性 'full'(0.35)/'none'(0)/数值或逗号多段
            flat(string): 固定伤害，'5' 或 '1,1,1'
            percent(string): 百分比伤害系数，'0.125' 或逗号多段
            true_damage(number): 真实伤害（无视减免）
            attr_damage(number): 属性伤害（只吃克制）
            attr_type(string): 属性伤害系别，空用 attack_type
            atk_stage(number): 攻击强化等级 -6~+6
            defense_stage(number): 防御强化等级 -6~+6
            hits(string): 连击次数 "1" 或随机区间 "20~60"
            power_span(string): 威力区间如 "150~300"（与 power 二选一）
            target_hp(number): 防守方最大体力（供百分比伤害）
        """
        _miss = self._db_missing()
        if _miss:
            return _miss
        return format_damage_report(
            self.kb,
            power=power, atk=atk, defense=defense, level=level,
            attack_type=attack_type, defend_type=defend_type,
            type_mult=type_mult, type_mult_cap=type_mult_cap,
            stab=stab, crit=crit, other=other, random=random,
            power_boost=power_boost, power_flat=power_flat,
            variable_power=variable_power,
            general_add=general_add, extra_add=extra_add,
            general_reduce=general_reduce, extra_reduce=extra_reduce,
            resist=resist, flat=flat, percent=percent,
            true_damage=true_damage, attr_damage=attr_damage,
            attr_type=attr_type, atk_stage=atk_stage,
            defense_stage=defense_stage, power_span=power_span,
            hits=hits, target_hp=target_hp,
        )


    @llm_tool(name="seer_recall")
    async def seer_recall(self, event: AstrMessageEvent, topic: str) -> str:
        """检索玩家此前补充过的赛尔号知识。

        Args:
            topic(string): 关键词，如「锁伤判定」
        """
        rows = self.kb.recall(topic)
        if not rows:
            return f"没有关于「{topic}」的历史补充。"
        return "\n".join(f"- {t}：{c}" for t, c in rows)

    @llm_tool(name="seer_remember")
    async def seer_remember(self, event: AstrMessageEvent, topic: str, content: str) -> str:
        """把玩家说过的机制/判定/数值记进知识库，以后优先使用。

        Args:
            topic(string): 主题词，如「锁伤判定」
            content(string): 一句话结论，尽量写明条件
        """
        t = str(topic or "").strip()
        c = str(content or "").strip()
        if len(t) < 2:
            return "主题太短，给一个有意义的名词再记（如「锁伤判定」）。"
        if len(c) < 8:
            return "结论太短，请把条件和数值写清楚再记。"
        # 来源由会话类型决定，不允许模型自称"玩家确认"——
        # 之前所有条目都写成 chat，导致 85% 的知识无法溯源。
        origin = "玩家口述" if self._is_private(event) else "群内转述·待核对"
        self.kb.remember(t, c, source=origin)
        self.kb.resolve_pending(t)
        pet_name = t.split("·")[0]
        if pet_name:
            self.kb.resolve_pending_by_pet(pet_name)
        return f"已记录（来源：{origin}）：{t} → {c}"


    @llm_tool(name="seer_glossary")
    async def seer_glossary(self, event: AstrMessageEvent, keyword: str = "", kind: str = "") -> str:
        """查官方词条（手册 effectDes）：语法判定用语 / 时点 / 专属名词 / 异常状态 / 通用效果名词 / 伤害类型 / 免疫。

        Args:
            keyword(string): 要查的名词，如「未触发」「吸血」「没夜之月」。留空且给了 kind 时按类别列出。
            kind(string): 可选，类别名：语法 / 时点 / 专属 / 异常 / 通用 / 伤害 / 免疫
        """
        # ★ 2026-11-25：keyword 原来是必填（schema required），bot 反馈「不给就报 missing argument」，
        #   而它确实需要「只给 kind 列出全类」这种用法 → 改成可选，留空走 categories/按类列出。
        keyword = str(keyword or "").strip()
        # 类别枚举、空结果提示、参数占位说明全部来自 glossary_view（和 CLI 共用）
        v = self.kb.glossary_view(keyword, kind, limit=6)
        sep = chr(10)

        if v["mode"] == "categories":
            names = "、".join(c[0] for c in v["categories"])
            return (f"请给出要查的名词，例如「吸血」「致命一击」。" + sep
                    + f"也可以按类别列：{names}（用 kind 参数）")

        if v.get("empty_hint"):
            return v["empty_hint"]

        if v["mode"] == "kind":
            lines = [f"【{v['kind']}·共 {len(v['rows'])} 条】"]
            for r in v["rows"][:20]:
                lines.append(f"- {r.get('name')}：{str(r.get('desc') or '')[:150]}")
            return sep.join(lines)

        if v["mode"] == "gem":
            lines = [f"【宝石·{v['keyword']}】"]
            for g in v["rows"]:
                _nm = str(g.get("gem") or "")
                lv = "" if "lv" in _nm.lower() else (f"lv{g['level']}" if g.get("level") else "")
                lines.append(f"- {g.get('gem')}{lv}：{g.get('effect')}（参数 {g.get('args')}）")
            return sep.join(lines)

        lines = [f"【词条·{v['keyword']}】"]
        for r in v["rows"]:
            desc = r.get("desc")
            if desc:
                lines.append(f"- [{r.get('src')}] {r.get('name')}：{desc}")
            else:
                lines.append(f"- [{r.get('src')}] {r.get('name')}")
        if v.get("args_hint"):
            lines.append(v["args_hint"])
        return sep.join(lines)


    @llm_tool(name="seer_rules")
    async def seer_rules(self, event: AstrMessageEvent, keyword: str = "") -> str:
        """查「玩家已确认的规则」与解析节点。给了 keyword 就先按关键词搜规则库。

        Args:
            keyword(string): 可选，如「未触发」「抗性取整」「弥沦之镜」。留空则只返回解析节点清单。
        """
        # 命中与解析节点都来自 facts_view（语义层，和 CLI 共用）
        v = self.kb.facts_view(keyword, limit=5)
        sep = chr(10)
        lines = []
        kw = v["keyword"]
        if kw:
            if v["hits"]:
                lines.append(f"【规则库·{kw}】")
                for h in v["hits"]:
                    lines.append(f"- {h['topic']}：{str(h['content'])[:400]}")
            else:
                # 用语义层给的 empty_hint 原文，别自己另写一套文案
                lines.append("【规则库】" + (v.get("empty_hint") or f"没搜到「{kw}」相关条目。"))
        if v.get("rules_text"):
            lines.append("〔解析节点清单〕")
            lines.append(v["rules_text"][:1200])
        return sep.join(lines) or "解析节点文件缺失。"


    @llm_tool(name="seer_ask")
    async def seer_ask(self, event: AstrMessageEvent, topic: str, question: str) -> str:
        """把无法从资料确定的判定点记成待确认，并请玩家解答。

        Args:
            topic(string): 主题，如「灭盖·魂印·免疫范围」
            question(string): 要问玩家的具体问题，一句话
        """
        self.kb.add_pending(topic, question)
        return f"已记为待确认：{topic}。请在回复里直接问玩家：{question}（得到答案后用 seer_remember 保存）"

    def _icon_path(self, pet_id: int) -> str:
        """把库里的魂印图标 blob 落到缓存文件，返回路径（失败返回空串）。"""
        try:
            got = self.kb.soulmark_icon_png(pet_id)
            if not got:
                return ""
            smid, blob = got
            cache_dir = os.path.join(self.data_dir, "icons")
            os.makedirs(cache_dir, exist_ok=True)
            path = os.path.join(cache_dir, f"{pet_id}_{smid}.png")
            if not os.path.exists(path):
                with open(path, "wb") as f:
                    f.write(blob)
            return path
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[赛尔知识库] 图标落盘失败: {exc}")
            return ""

    def _icon_result(self, event: AstrMessageEvent, text: str, pet_id: int):
        """带图标的回复：图片 + 文本；没有图标就纯文本。"""
        path = self._icon_path(pet_id) if self._c("attach_icon", True) else ""
        if not path:
            return event.plain_result(text)
        try:
            chain = event.make_result()
            chain.file_image(path)
            chain.message(text)
            return chain
        except Exception:  # noqa: BLE001
            return event.plain_result(text)

    # ---------------- 命令 ----------------

    @filter.command("深挖开", alias={"专注"})
    async def cmd_focus_on(self, event: AstrMessageEvent):
        if not self._is_private(event):
            yield event.plain_result("专注模式只在私聊里用，群里请直接 /深挖 精灵名。")
            return
        minutes = int(self._c("focus_minutes", 30))
        text = (getattr(event, "message_str", "") or "").strip()
        tail = text.split(maxsplit=1)[-1].strip() if " " in text else ""
        if tail.isdigit():
            minutes = max(5, min(180, int(tail)))
        set_focus(self._data_root, self._umo(event), minutes)
        yield event.plain_result(
            f"已进入专注模式（{minutes} 分钟）：这段时间只谈赛尔机制，"
            f"其他插件的注入会被压掉。发 /深挖关 可提前退出。"
        )

    @filter.command("深挖关", alias={"结束深挖"})
    async def cmd_focus_off(self, event: AstrMessageEvent):
        had = clear_focus(self._data_root, self._umo(event))
        yield event.plain_result("已退出专注模式。" if had else "当前不在专注模式。")

    @filter.command("绑定")
    async def cmd_bind_account(self, event: AstrMessageEvent):
        """把 QQ 和游戏账号绑起来（**只在私聊**）。一个 QQ 可以绑多个号。"""
        if not self._is_private(event):
            yield event.plain_result("绑定只走私聊 —— 群里贴密码等于公开。")
            return
        args = self._cmd_args(event)
        if len(args) < 2:
            yield event.plain_result(
                "用法：/绑定 米米号 密码\n"
                "可以绑多个号，**第一个自动成为默认**（/兑换 不指定号时用它）。\n"
                "只在私聊发，我不会回显密码。")
            return
        mmid_s, pwd = args[0].strip(), args[1].strip()
        if not mmid_s.isdigit() or len(mmid_s) < 6:
            yield event.plain_result("米米号看着不对（应该是 6 位以上的纯数字）。")
            return
        qq = self._qq(event)
        if not qq:
            yield event.plain_result("认不出你的 QQ 号，换私聊再试一次。")
            return
        try:
            from .seer_redeem import bind as _bind
            from .seer_redeem import describe_binds

            became_default = _bind(self._data_root, qq, int(mmid_s), pwd)
        except Exception as e:      # noqa: BLE001
            yield event.plain_result(f"存不进去：{type(e).__name__}: {e}")
            return
        yield event.plain_result(
            f"已绑定 {mmid_s}" + ("（默认号）" if became_default else "")
            + "，密码加密保存、不会回显。\n"
            + describe_binds(self._data_root, qq)
            + "\n\n群里发 `兑换 兑换码` 就会换；要指定号就 `兑换 码 米米号`。\n"
            + "（建议把刚才那条带密码的消息删掉）")

    @filter.command("我的号", alias={"绑定列表"})
    async def cmd_my_accounts(self, event: AstrMessageEvent):
        """看看自己绑了哪些米米号、哪个是默认。"""
        from .seer_redeem import describe_binds

        yield event.plain_result(describe_binds(self._data_root, self._qq(event)))

    @filter.command("默认")
    async def cmd_set_default(self, event: AstrMessageEvent):
        """把某个已绑的号设为默认。"""
        args = self._cmd_args(event)
        mmid_s = args[0].strip() if args else ""
        if not mmid_s.isdigit():
            yield event.plain_result("用法：/默认 米米号（得先 /绑定 过）")
            return
        from .seer_redeem import set_default

        ok = set_default(self._data_root, self._qq(event), int(mmid_s))
        yield event.plain_result(
            f"默认号已改成 {mmid_s}。" if ok else f"你没绑过 {mmid_s}，先私聊 /绑定 加进来。")

    @filter.command("兑换")
    async def cmd_redeem_code(self, event: AstrMessageEvent):
        """用绑定的账号兑换兑换码 —— **只认绑定本人的 QQ 号**。"""
        qq = self._qq(event)
        try:
            from .seer_redeem import do_redeem, list_binds
        except Exception as e:      # noqa: BLE001
            yield event.plain_result(f"兑换模块加载失败：{type(e).__name__}: {e}")
            return
        if not qq or not list_binds(self._data_root, qq):
            # 没绑定的人：群里一律不理（防别人借 bot 挤号），私聊才给用法
            if self._is_private(event):
                yield event.plain_result("你还没绑定账号。私聊发：/绑定 米米号 密码")
            return
        args = self._cmd_args(event)
        code = args[0].strip() if args else ""
        which = args[1].strip() if len(args) > 1 and args[1].strip().isdigit() else ""
        if not code:
            yield event.plain_result("用法：/兑换 兑换码 [米米号]（不给米米号就用默认号）")
            return
        yield event.plain_result("正在上号兑换，稍等…")
        _acc = str(self._c("seer_account", "") or "") or None
        _pwd = str(self._c("seer_password", "") or "") or None
        msg = await do_redeem(
            self._data_root, qq, code, int(which) if which else None,
            account=_acc, password=_pwd, io_lock=self._seer_io_lock,
        )
        yield event.plain_result(msg)

    @filter.command("兑换记录")
    async def cmd_redeem_log(self, event: AstrMessageEvent):
        """看自己最近几次兑换的**完整结果**（含原始包，排查用）。只认绑定本人。"""
        qq = self._qq(event)
        try:
            from .seer_redeem import format_traces, list_binds, recent_traces
        except Exception as e:      # noqa: BLE001
            yield event.plain_result(f"兑换模块加载失败：{type(e).__name__}: {e}")
            return
        binds = list_binds(self._data_root, qq) if qq else []
        if not binds:
            if self._is_private(event):
                yield event.plain_result("你还没绑定账号。私聊发：/绑定 米米号 密码")
            return
        args = self._cmd_args(event)
        n = 5
        if args and args[0].strip().isdigit():
            n = max(1, min(20, int(args[0].strip())))
        # 只看**自己绑的那些号**的记录（记录文件是全服的，别串号）
        recs = recent_traces(self._data_root, mmids=[m for m, _ in binds], limit=n)
        yield event.plain_result(format_traces(recs))

    @filter.command("解绑")
    async def cmd_unbind(self, event: AstrMessageEvent):
        """删掉绑定关系和加密后的密码（给米米号就只删那个，不给就全删）。"""
        args = self._cmd_args(event)
        mmid_s = args[0].strip() if args else ""
        qq = self._qq(event)
        try:
            from .seer_redeem import unbind as _unbind

            n = _unbind(self._data_root, qq,
                        int(mmid_s) if mmid_s.isdigit() else None) if qq else 0
        except Exception as e:      # noqa: BLE001
            yield event.plain_result(f"解绑失败：{type(e).__name__}: {e}")
            return
        yield event.plain_result(
            f"已解绑 {n} 个号，密码从库里删掉了。" if n else "没解到（本来就没绑）。")

    @llm_tool(name="seer_redeem")
    async def tool_seer_redeem(self, event: AstrMessageEvent,
                               code: str, account: str = "") -> str:
        """帮发言者把兑换码兑换到其自己绑定的赛尔号（仅用户给出原码时调用；查历史结果请让用户发 /兑换记录）。

        Args:
            code(string): 兑换码原文，原样传勿修改大小写或空格
            account(string): 米米号，留空走其默认绑定号
        """
        qq = self._qq(event)
        try:
            from .seer_redeem import do_redeem, list_binds
        except Exception as e:      # noqa: BLE001
            return f"兑换模块加载失败：{type(e).__name__}: {e}"
        if not qq or not list_binds(self._data_root, qq):
            return "这个人还没绑账号。让他私聊我发 `/绑定 米米号 密码`，绑完再换。"
        a = str(account or "").strip()
        which = int(a) if a.isdigit() and len(a) >= 6 else None
        _acc = str(self._c("seer_account", "") or "") or None
        _pwd = str(self._c("seer_password", "") or "") or None
        return await do_redeem(
            self._data_root, qq, str(code or "").strip(), which,
            account=_acc, password=_pwd, io_lock=self._seer_io_lock,
        )

    @filter.command("展示位")
    async def cmd_showcase(self, event: AstrMessageEvent):
        """看某个号**个人资料页展示的 4 只**精灵的配装（刻印/性格/学习力），出图 + 文字。

        ★ 和「查阵容」不是一回事（2026-11-28 实测零重合）：
          阵容走 41635（12 格，刻印只有实例 ID，推不出名字）；
          展示位走 41298 mode5（4 只，能给刻印模板 + 等级 + 宝石）。
          41298 不含套装/称号/战队，所以**不给最终面板六项**。
        """
        from .seer_showcase import format_showcase

        args = self._cmd_args(event)
        mmid = args[0].strip() if args else ""
        if not mmid.isdigit():
            yield event.plain_result(
                "用法：`/展示位 米米号`\n"
                "看对方**个人主页展示的那 4 只**装了什么刻印（不是对战 12 格阵容）。")
            return
        yield event.plain_result(f"正在查 {mmid} 的展示位…")
        try:
            data = await self._query_showcase(int(mmid))
        except Exception as exc:      # noqa: BLE001
            yield event.plain_result(f"查询失败：{type(exc).__name__}: {exc}")
            return

        text = format_showcase(data)
        if data.get("error") or not data.get("pets"):
            yield event.plain_result(text)
            return

        png = await self._showcase_image(data)
        if png:
            await self._send_image(event, png, "展示位图")
        else:
            text += "\n（图没渲出来，只有文字）"
        yield event.plain_result(text)


    @llm_tool(name="seer_showcase")
    async def tool_seer_showcase(self, event: AstrMessageEvent, mmid: str) -> str:
        """查米米号个人主页展示位 4 只精灵配装（天赋/性格/学习力/三槽刻印与宝石）并直接发 2×2 图。

        不含套装/称号/战队，勿自行补报最终面板六项；与 12 格对战阵容（seer_roster）是两套数据。

        Args:
            mmid(string): 纯数字米米号
        """
        try:
            from .seer_showcase import format_showcase
        except Exception as e:      # noqa: BLE001
            return f"展示位模块加载失败：{type(e).__name__}: {e}"
        t = str(mmid or "").strip()
        if not t.isdigit():
            return "要查谁的展示位？把米米号告我（纯数字）。"
        try:
            data = await self._query_showcase(int(t))
        except Exception as exc:      # noqa: BLE001
            return f"查 {t} 的展示位失败：{type(exc).__name__}: {exc}"
        text = format_showcase(data)
        if data.get("error") or not data.get("pets"):
            return text
        png = await self._showcase_image(data)
        if png:
            await self._send_image(event, png, "展示位图")
        else:
            text += "\n（图没渲出来，只有文字）"
        return text

    @filter.command("配招")
    async def cmd_show_moveset(self, event: AstrMessageEvent):
        """查看库里已定型的配招原文（不查外部数据源）。"""
        text = (getattr(event, "message_str", "") or "").strip()
        name = text.split(maxsplit=1)[-1].strip() if " " in text else ""
        if not name or name == text:
            yield event.plain_result("用法：/配招 精灵名")
            return
        pets = self.kb.find_pets(name)
        if not pets:
            yield event.plain_result(f"没查到精灵「{name}」。")
            return
        pid, pname = pets[0]
        fixed = self.kb.get_moveset(pid)
        if not fixed:
            yield event.plain_result(f"「{pname}」还没有定型配招，用 /定型 精灵 技能1 技能2… 设置。")
            return
        detail = self.kb.get_moveset_detail(pid) or self._build_moveset_detail(pname, fixed, pid)
        if not self.kb.get_moveset_detail(pid):
            self.kb.set_moveset(pid, fixed, detail=detail)
        for chunk in self._split(detail, 900):
            yield event.plain_result(chunk)

    @filter.command("同步数据")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_sync_manual(self, event: AstrMessageEvent):
        yield event.plain_result("开始从手册仓库同步数据，请稍候…")
        from .manual_sync import fetch_icons, sync as sync_manual   # 惰性导入，别压启动
        try:
            result = await sync_manual(self.kb.manual_db_dir())
        except Exception as exc:  # noqa: BLE001
            yield event.plain_result(f"同步失败：{exc}")
            return
        lines = [f"{k}: {v}" for k, v in result.items()]
        try:
            ids = self.kb.status_icon_ids()
            ok, total = await fetch_icons(ids, os.path.join(self.kb.manual_db_dir(), "icons"))
            lines.append(f"异常图标: {ok}/{total}")
        except Exception as exc:  # noqa: BLE001
            lines.append(f"异常图标下载失败：{exc}")
        yield event.plain_result("同步完成：\n" + "\n".join(lines))

    @filter.command("名词")
    async def cmd_terms(self, event: AstrMessageEvent):
        text = (getattr(event, "message_str", "") or "").strip()
        name = text.split(maxsplit=1)[-1].strip() if " " in text else ""
        if not name or name == text:
            yield event.plain_result("用法：/名词 精灵名")
            return
        # 先按「名词」精确查，查不到再当精灵名
        hit = self.kb.term_lookup_any(name)
        if hit:
            lines = [f"【名词·{name}】"]
            for it in hit["items"]:
                who = f"（{it['pet']}）" if it.get("pet") else ""
                lines.append(f"- {it['name']}{who}：{it['desc']}")
            text = "\n".join(lines)
            # 名词本身没有可靠的独立图标（库里的 effectIcon 是按 icon_id 存的，
            # 与 glossary id 不同源，硬配会张冠李戴），所以只发文字。
            for chunk in self._split(text, 900):
                yield event.plain_result(chunk)
            return
        pets = self.kb.find_pets(name)
        if not pets:
            yield event.plain_result(f"没查到「{name}」。可以试试精灵名，或者直接问这个词的意思。")
            return
        pid, pname = pets[0]
        data = self.kb.pet_terms(pid)
        lines = [f"【{pname}·专属名词】"]
        for item in data["defined"]:
            lines.append(f"- {item['name']}：{item['desc']}")
        if not data["defined"]:
            lines.append("- 库里没收录")
        if data["mentioned"]:
            lines.append("文中还提到：" + "、".join(x["name"] for x in data["mentioned"]))
        chunks = self._split("\n".join(lines), 900)
        for i, chunk in enumerate(chunks):
            yield (self._icon_result(event, chunk, pid) if i == 0 else event.plain_result(chunk))

    @filter.command("标签")
    async def cmd_tag(self, event: AstrMessageEvent):
        text = (getattr(event, "message_str", "") or "").strip()
        tag = text.split(maxsplit=1)[-1].strip() if " " in text else ""
        if not tag or tag == text:
            stats = self.kb.tag_stats()[:12]
            body = "｜".join(f"{t} {c}" for t, c in stats) or "（还没建标签）"
            yield event.plain_result("标签统计：" + body + "\n用法：/标签 免疫异常")
            return
        total, rows = self.kb.tag_search(tag, 20)
        if not total:
            yield event.plain_result(f"没有标签「{tag}」。")
            return
        lines = [f"{'技能' if k == 'skill' else '魂印'}｜{n}" for k, n, _ in rows]
        for chunk in self._split(f"【标签·{tag}】共 {total} 条\n" + "\n".join(lines), 900):
            yield event.plain_result(chunk)

    @filter.command("池子")
    async def cmd_pool(self, event: AstrMessageEvent):
        text = (getattr(event, "message_str", "") or "").strip()
        arg = text.split(maxsplit=1)[-1].strip() if " " in text else ""
        if arg == text:
            arg = ""
        pools = self.kb.pool_list()
        ranks = self.kb.rank_ban_list()
        if not pools and not ranks:
            yield event.plain_result("还没有池子数据，先跑 /同步数据。")
            return
        if not arg:
            # ★ 2026-12-12：原来整块挂在「【大师模式·费用/禁用池】」标题下，
            #   把竞技的 ban_* 也塞进去了（限0/限2/限3 被说成大师，串味）。
            #   现在按 key 前缀分组，和 render_pool_card 的 POOL_MODES 三个 tab 对齐：
            #   ban_* = 竞技限制池 / expert_* = 专家禁用池 / cost_* = 大师竞技点
            arena = [p for p in pools if str(p.get("key", "")).startswith("ban_")]
            # 顺序对齐出图（render_pool_card 的 arena：禁止池 → 限制池 → 准限制池），
            # 不跟 pvp.db 的行序（那边是 ban_2/ban_3/ban_0）
            arena.sort(key=lambda p: {"ban_0": 0, "ban_2": 1, "ban_3": 2}.get(
                str(p.get("key", "")), 9))
            expert = [p for p in pools if str(p.get("key", "")).startswith("expert_")]
            master = [p for p in pools if str(p.get("key", "")).startswith("cost_")]
            lines = []
            for title, group in (
                ("【竞技限制池】禁止池 / 限制池 / 准限制池", arena),
                ("【专家禁用池】", expert),
                ("【大师竞技点】按编队消耗点数分档", master),
            ):
                if not group:
                    continue
                lines.append(title)
                for p in group:
                    lines.append(
                        f"- {p['label']}：{len(p['pets'])} 只"
                        f"（截止 {p['deadline'] or '未标注'}）"
                    )
            if ranks:
                lines.append("【竞技限制池·往期投票】仅历史快照，当前名单以上面「竞技限制池」为准")
                for r in ranks[:4]:
                    flag = "（进行中）" if r["active"] else ""
                    start = datetime.fromtimestamp(r["start"]).strftime("%m-%d") if r["start"] else "?"
                    end = datetime.fromtimestamp(r["end"]).strftime("%m-%d") if r["end"] else "?"
                    lines.append(
                        f"- 第{r['period']}期"
                        + (f"·名额 {r['quota']}" if r.get("quota") else "")
                        + f"：{len(r['pets'])} 只｜{start}~{end}{flag}"
                    )
            lines.append("用法：/池子 35 或 /池子 竞技 或 /池子 盖亚")
            yield event.plain_result("\n".join(lines))
            return
        # ★ 词表只有一个真源：`db.POOL_GROUPS`（2026-12-12 收敛）。
        #   原来这里硬编码 `("竞技", "限制", "竞技池")`，和 pool_match / 出图各有一套口径，
        #   于是「竞技」在三个入口能给出三种名单。
        #   ★ 行为变化：「限制」不在 POOL_GROUPS 里（它跟 ban_2 的 label「限制池（限2）」撞词），
        #     所以 `/池子 限制` 现在落到下面的 pool_match → **只给限制池（限2）**，
        #     不再一次给三档。要三档请说 `/池子 竞技`。
        _ban_grp = [p for p in (self.kb.pool_group(arg) or [])
                    if str(p.get("key", "")).startswith("ban_")]
        if _ban_grp:
            blocks = [
                f"【{p['label']}】{len(p['pets'])} 只\n" + "、".join(p["pets"])
                for p in _ban_grp
            ]
            tail = ""
            if ranks:
                r = ranks[0]
                start = datetime.fromtimestamp(r["start"]).strftime("%m-%d") if r["start"] else "?"
                end = datetime.fromtimestamp(r["end"]).strftime("%m-%d") if r["end"] else "?"
                tail = (
                    f"\n\n（往期投票参考：第{r['period']}期 {start}~{end}，"
                    f"{'进行中' if r['active'] else '已结束'}；"
                    "上面的名单是当前生效的，以手册 pvp.db 为准）"
                )
            for chunk in self._split("\n\n".join(blocks) + tail, 900):
                yield event.plain_result(chunk)
            return
        _grp = self.kb.pool_group(arg)
        if _grp:
            # 非 ban 组（「大师」「大师竞技点」「费用池」）走共用排版，
            # 别在这儿再写一份 —— 组名真源在 db.POOL_GROUPS。
            for chunk in self._split(self._pool_group_text(_grp), 900):
                yield event.plain_result(chunk)
            return
        matched = self.kb.pool_match(arg)
        if matched:
            head = f"【{matched['label']}】{len(matched['pets'])} 只"
            for chunk in self._split(head + "\n" + "、".join(matched["pets"]), 900):
                yield event.plain_result(chunk)
            return
        found = self.kb.pool_search(arg)
        if found:
            lines = [f"【{arg} 所在池】"]
            for p in found:
                lines.append(f"- {p['label']}（{len(p['pets'])} 只，截止 {p['deadline'] or '未标注'}）")
            yield event.plain_result("\n".join(lines))
            return
        yield event.plain_result(f"没查到「{arg}」，既不是池子名也不在池子里。")

    @filter.command("专栏")
    async def cmd_doc(self, event: AstrMessageEvent):
        text = (getattr(event, "message_str", "") or "").strip()
        kw = text.split(maxsplit=1)[-1].strip() if " " in text else ""
        if not kw or kw == text:
            yield event.plain_result("用法：/专栏 关键词（如 免死、时点、伤害流程）")
            return
        concepts = self.kb.doc_concepts_search(kw, 4)
        rules = self.kb.doc_rules_search(kw, 6)
        rows = self.kb.doc_search(kw, 2)
        if not concepts and not rules and not rows:
            yield event.plain_result(f"专栏里没搜到「{kw}」。")
            return
        lines = [f"【专栏·{kw}】"]
        if concepts:
            lines.append("〔概念〕")
            for c in concepts:
                lines.append(f"- {c['term']}：{c['definition']}（{c['title'].replace('【赛尔号】','')}）")
        if rules:
            lines.append("〔判定〕")
            for r in rules:
                lines.append(f"- 条件：{r['condition']}\n  结论：{r['conclusion']}（{r['title'].replace('【赛尔号】','')}）")
        for r in rows:
            lines.append(f"- 原文：《{r['title']}》{r['snippet'][:160].strip()}")
        for chunk in self._split("\n".join(lines), 900):
            yield event.plain_result(chunk)

    @filter.command("异常分类", alias={"异常总表", "异常列表"})
    async def cmd_status_list(self, event: AstrMessageEvent):
        text = (getattr(event, "message_str", "") or "").strip()
        arg = text.split(maxsplit=1)[-1].strip() if " " in text else ""
        if arg == text:
            arg = ""
        # 先按「状态名」精确查
        one = [x for x in self.kb.status_list(limit=200) if arg and x["name"] == arg]
        if one:
            x = one[0]
            body = f"【异常状态·{x['name']}】\n分类：{x['category']}"
            if x.get("resist"):
                body += f"｜抗性：{x['resist']}"
            body += f"\n效果：{x['desc']}"
            path = self.kb.status_icon_path(x["name"]) if self._c("attach_icon", True) else ""
            if path:
                try:
                    chain = event.make_result()
                    chain.file_image(path)
                    chain.message(body)
                    yield chain
                    return
                except Exception:  # noqa: BLE001
                    pass
            yield event.plain_result(body)
            return
        cat = arg
        items = self.kb.status_list(cat)
        if not items:
            yield event.plain_result("没有匹配的异常状态。用法：/异常分类 控制 或 /异常分类 弱化 或 /异常分类 附属")
            return
        lines = [
            (f"{x['category']}｜{x['name']}" + (f"｜抗性{x['resist']}" if x.get('resist') else "")
             + f"：{x['desc']}")
            for x in items
        ]
        for chunk in self._split("【异常状态】" + "\n".join(lines), 900):
            yield event.plain_result(chunk)

    @filter.command("忘记")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_forget_fact(self, event: AstrMessageEvent):
        text = (getattr(event, "message_str", "") or "").strip()
        kw = text.split(maxsplit=1)[-1].strip() if " " in text else ""
        if not kw or kw == text:
            yield event.plain_result("用法：/忘记 关键词（会删掉 topic 或内容里含该词的规则）")
            return
        removed = self.kb.delete_facts(kw)
        if not removed:
            yield event.plain_result(f"没有匹配「{kw}」的规则。")
            return
        yield event.plain_result(f"已删除 {len(removed)} 条：\n" + "\n".join(f"- {t}" for t in removed[:8]))

    @filter.command("记外号", alias={"加外号", "加别名", "登记别名"})
    async def cmd_alias_add(self, event: AstrMessageEvent):
        """群里加/改俗称：/记外号 <外号> <精灵名或ID> [备注]"""
        text = (getattr(event, "message_str", "") or "").strip()
        rest = text.split(maxsplit=1)[-1].strip() if " " in text else ""
        parts = [p for p in rest.split() if p]
        if len(parts) < 2:
            yield event.plain_result(
                "用法：/记外号 外号 精灵名或ID [备注]\n"
                "例：/记外号 巢子 灵巢\n"
                "     /记外号 巢子 4599 群友叫法"
            )
            return
        alias, target = parts[0], parts[1]
        note = " ".join(parts[2:]).strip() or "群聊登记"

        # 解析目标：ID → 俗称 → 名字/模糊
        pid = None
        if target.isdigit():
            row = self.kb._q("select id from pet where id=?", (int(target),))
            if row:
                pid = int(row[0][0])
        if pid is None:
            pid = self.kb.alias_lookup(target)
        if pid is None:
            hits = self.kb.find_pets(target)
            if hits:
                pid = int(hits[0][0])
        if pid is None:
            yield event.plain_result(f"找不到精灵「{target}」，确认下名字或换成 pet_id。")
            return

        row = self.kb._q("select name from pet where id=?", (pid,))
        pname = row[0][0] if row else f"#{pid}"
        old = self.kb.alias_lookup(alias)
        self.kb.add_alias(alias, pid, note)
        msg = f"✅ 已记：「{alias}」→ {pname}（#{pid}）"
        if old and old != pid:
            row2 = self.kb._q("select name from pet where id=?", (old,))
            msg += f"\n（原来指向 {row2[0][0] if row2 else '#' + str(old)}，已覆盖）"
        yield event.plain_result(msg)

    @llm_tool(name="seer_alias_add")
    async def seer_alias_add(
        self, event: AstrMessageEvent, alias: str, pet: str, note: str = ""
    ) -> str:
        """记录玩家给的俗称/外号 → 精灵，写进 kb.pet_alias（同名会覆盖）。

        玩家说「XX 就是 YY」「XX 是 YY 的外号」「以后说 XX 指 YY」时调用。

        Args:
            alias(string): 俗称/外号，如「巢子」
            pet(string): 目标精灵名或 ID，如「灵巢」或「4599」
            note(string): 备注，可留空
        """
        a = str(alias or "").strip()
        t = str(pet or "").strip()
        if not a or not t:
            return "需要同时给出外号和目标精灵。"
        pid = None
        if t.isdigit():
            row = self.kb._q("select id from pet where id=?", (int(t),))
            if row:
                pid = int(row[0][0])
        if pid is None:
            pid = self.kb.alias_lookup(t)
        if pid is None:
            hits = self.kb.find_pets(t)
            if hits:
                pid = int(hits[0][0])
        if pid is None:
            return f"找不到精灵「{t}」，请确认正式名字或 pet_id 后再记。"
        row = self.kb._q("select name from pet where id=?", (pid,))
        pname = row[0][0] if row else f"#{pid}"
        self.kb.add_alias(a, pid, str(note or "").strip() or "群聊登记")
        return f"已记录：外号「{a}」→ {pname}（#{pid}）"

    @filter.command("技能")
    async def cmd_skill_probe(self, event: AstrMessageEvent):
        """直接打印 seer_skill 会返回的原文，便于排查。"""
        text = (getattr(event, "message_str", "") or "").strip()
        name = text.split(maxsplit=1)[-1].strip() if " " in text else ""
        if not name or name == text:
            yield event.plain_result("用法：/技能 技能名")
            return
        info = self.kb.skill_info(name)
        if not info:
            yield event.plain_result(f"未收录技能「{name}」。")
            return
        _t = info.get("skill_type") or info.get("type") or ""
        parts = [f"【{info['name']}】{_t}系"]
        if info["power"]:
            parts.append(f"威力{info['power']}")
        if info["pp"]:
            parts.append(f"PP{info['pp']}")
        if info["accuracy"] is not None:
            parts.append(f"命中{info['accuracy']}")
        if info.get("atk_num"):
            parts.append(f"攻击{info['atk_num']}次")
        if info.get("must_hit"):
            parts.append("必中")
        cat = {1: "物理", 2: "特殊", 4: "属性"}.get(info.get("category_id"))
        if cat:
            parts.append(cat)
        body = "\n".join(f"- {x}" for x in info.get("effects") or []) or ("（无独立效果条目）" + (info.get("info") or ""))
        yield event.plain_result("｜".join(parts) + "\n效果：\n" + body)

    @filter.command("定型")
    async def cmd_set_moveset(self, event: AstrMessageEvent):
        text = (getattr(event, "message_str", "") or "").strip()
        parts = text.split()
        if len(parts) < 3:
            yield event.plain_result(
                "用法：/定型 精灵名 第五技能 技能1 技能2 技能3 技能4\n"
                "赛尔号配招是 4 个普通技能 + 1 个第五（第五单独占一格，共 5 格）。\n"
                "例：/定型 柯尔霍德 王·冥津哑噤 丧月之夜 雾影界天 王·融冬诉死 寒渊之殇"
            )
            return
        name, skills = parts[1], parts[2:]
        pets = self.kb.find_pets(name)
        if not pets:
            yield event.plain_result(f"没查到精灵「{name}」。")
            return
        pid, pname = pets[0]
        _sg = self.kb.pet_skills_grouped(pid)
        owned = {x["name"] for x in
                 (_sg["fifth_new"] + _sg["fifth_old"] + _sg["new_skills"] + _sg.get("lv0", []) + _sg["legacy"])}
        unknown = [x for x in skills if x not in owned]
        if unknown:
            yield event.plain_result(
                f"这些技能不在「{pname}」的技能表里：" + "、".join(unknown)
                + "\n用 /深挖 " + pname + " 可以看到全部可选技能。"
            )
            return
        groups = self.kb.pet_skills_grouped(pid)
        fifth_names = {y["name"] for y in groups["fifth_new"] + groups["fifth_old"]}
        fifths = [x for x in skills if x in fifth_names]
        if len(fifths) > 1:
            yield event.plain_result("第五技能只能带一个，请去掉多余的那条：" + "、".join(fifths))
            return
        normal = [x for x in skills if x not in fifth_names]
        if len(normal) > 4:
            yield event.plain_result(
                f"普通技能最多 4 个（现在 {len(normal)} 个）。第五单独占一格，总共 5 格。"
            )
            return
        if len(skills) > 5:
            yield event.plain_result("配招最多 5 格：4 个普通技能 + 1 个第五。")
            return
        self.kb.set_moveset(pid, skills)
        tail = "" if fifths else "\n（这次没带第五，要带的话用 /定型 重新写一遍）"
        yield event.plain_result(
            f"已把「{pname}」的配招定型为：" + "、".join(skills)
            + f"\n结构：第五 1 格 + 普通 {len(normal)} 格" + tail
            + "\n以后 /深挖 会直接按这个显示。"
        )

    @filter.command("解除定型")
    async def cmd_clear_moveset(self, event: AstrMessageEvent):
        text = (getattr(event, "message_str", "") or "").strip()
        name = text.split(maxsplit=1)[-1].strip() if " " in text else ""
        if not name or name == text:
            yield event.plain_result("用法：/解除定型 精灵名")
            return
        pets = self.kb.find_pets(name)
        if not pets:
            yield event.plain_result(f"没查到精灵「{name}」。")
            return
        ok = self.kb.clear_moveset(pets[0][0])
        yield event.plain_result(("已解除「%s」的定型配招。" % pets[0][1]) if ok else "这只精灵没有定型配招。")

    @filter.command("深挖状态", alias={"赛尔状态"})
    async def cmd_status(self, event: AstrMessageEvent):
        pet_n = "可用" if self.kb.available() else "未找到 SeerAPI 库"
        yield event.plain_result(
            f"赛尔知识库：{pet_n}｜玩家补充 {self.kb.fact_count()} 条"
            f"｜待确认 {len(self.kb.list_pending(50))} 条"
            f"｜专注模式 {'开' if self._focus_active(event) else '关'}\n"
            "用法：/深挖 精灵名（群里看数据用「精灵」卡片，想要分析用 /深挖 或私聊）"
        )

    @filter.command("深挖", alias={"赛尔"})
    async def cmd_pet(self, event: AstrMessageEvent):
        text = (getattr(event, "message_str", "") or "").strip()
        name = text.split(maxsplit=1)[-1].strip() if " " in text else ""
        if not name or name == text:
            yield event.plain_result("用法：/深挖 精灵名\n深挖会列出属性、种族值、魂印与技能，之后可以继续追问机制。")
            return
        text_out = self._pet_text(name)
        for chunk in self._split(text_out, 900):
            yield event.plain_result(chunk)

    def _pet_text(self, name: str) -> str:
        pets = self.kb.find_pets(name)
        if not pets:
            return f"没查到「{name}」，换个写法试试？"
        pid, pname = pets[0]
        both = self.kb.pet_stats_both(pid)
        stats = both.get("awakened") or both.get("base") or {}
        marks = self.kb.pet_soulmarks(pid)
        line = f"【{pname}】{self.kb.pet_type(pid)}"
        fixed = self.kb.get_moveset(pid)
        if fixed:
            detail = self.kb.get_moveset_detail(pid) or self._build_moveset_detail(pname, fixed, pid)
            if not self.kb.get_moveset_detail(pid):
                self.kb.set_moveset(pid, fixed, detail=detail)
            line += "\n✅ 已定型配招（固定，直接给原文）：\n" + detail
        if stats:
            cn = {"atk": "攻击", "def": "防御", "sp_atk": "特攻", "sp_def": "特防", "spd": "速度", "hp": "体力"}
            label = "种族值（觉醒后）" if "awakened" in both else "种族值"
            line += "\n" + label + "：" + "　".join(f"{cn[k]} {stats.get(k)}" for k in cn)
            if "awakened" in both and "base" in both:
                b = both["base"]
                line += "\n觉醒前：" + "　".join(f"{cn[k]} {b.get(k)}" for k in cn)
        if marks:
            line += "\n魂印：" + "；".join(marks)
        rules = self.kb.facts_for_pet(pname)
        if rules:
            line += "\n📌 已确认规则（最多列 3 条，完整版私聊问）：\n" + "\n".join(
                f"- {t.split('·')[-1]}：{c[:100]}" for t, c in rules[:3]
            )

        # 专属效果（魂印里提到的也展开）
        effects = self.kb.pet_effects(pid)
        if effects:
            line += "\n专属效果：" + "；".join(f"{e['name']}={e['desc'][:90]}" for e in effects)
        elif marks:
            mentioned = []
            for m in marks:
                for eff in self.kb.mentioned_effects(pid, m):
                    mentioned.append(f"{eff['name']}={eff['desc'][:90]}")
            if mentioned:
                line += "\n魂印提到的效果：" + "；".join(mentioned)

        # 技能：第五二选一，新增优先，其余按学习等级
        g = self.kb.pet_skills_grouped(pid)
        if g["fifth_new"]:
            f = g["fifth_new"][0]
            line += f"\n第五（一般带这条）：{f['name']}" + (f"({f['power']})" if f["power"] else "")
        if g["fifth_old"]:
            line += "\n旧第五（可替换，通常不用）：" + "、".join(x["name"] for x in g["fifth_old"])
        if g["new_skills"]:
            line += "\n新增技能：" + "、".join(
                f"{x['name']}" + (f"({x['power']})" if x["power"] else "") for x in g["new_skills"]
            )
        if g.get("lv0"):
            line += "\n★ Lv0·道具开启的补强技能（重点看）：" + "、".join(
                f"{x['name']}" + (f"({x['power']})" if x["power"] else "") for x in g["lv0"]
            )
        if g["legacy"]:
            line += "\n其余可选（按需求，不按威力）：" + "、".join(
                f"{x['name']}" + (f"({x['power']})" if x["power"] else "") for x in g["legacy"][:5]
            )
        line += "\n（想看机制分析：私聊问「" + pname + "的魂印怎么判」，我会按解析节点拆解；不确定的会问你）"
        return line

    # ══════════════════════════════════════════════════════════
    # 游戏内实时查询：巅峰战绩 / 12 只阵容
    #   · 两个工具彻底分开，用户只问哪个就调哪个
    #   · 群里不要求 @（2026-11-19 去掉；老「必须 @」规则 11-06 的文档已作废）
    #   · 服务账号同一时刻只能一个在线 → 全部走 _seer_io_lock 串行
    # ══════════════════════════════════════════════════════════
    # （原 _need_at 死函数 2026-12-15 删：11-19 去 @ 后已无调用点）

    def _gateway_client(self):
        """可选本地游戏协议网关薄客户端；未配置 gateway_url / SEER_GATEWAY_URL 时返回 None。"""
        url = str(self._c("gateway_url", "") or os.environ.get("SEER_GATEWAY_URL") or "").strip()
        if not url:
            return None
        token = str(self._c("gateway_token", "") or os.environ.get("SEER_GATEWAY_TOKEN") or "").strip()
        from .gateway_client import SeerGatewayClient
        return SeerGatewayClient(url, token=token)

    def _seer_creds(self) -> tuple[str, str]:
        """服务账号：插件配置优先，环境变量兜底。不写日志、不回显。"""
        acc = str(self._c("seer_account", "") or "").strip()
        pwd = str(self._c("seer_password", "") or "").strip()
        if not acc:
            acc = (os.environ.get("SEER_ACCOUNT") or "").strip()
        if not pwd:
            pwd = (os.environ.get("SEER_PASSWORD") or "").strip()
        return acc, pwd

    async def _query_showcase(self, target: int) -> dict:
        """展示位查询的**唯一入口**：配置里的服务账号 + 全局 IO 锁。

        ★ 2026-11-28 bot 报「两个入口都调不起来」的根因就在这里：
          原来两条入口直连 `query_showcase_sync(target)`，模块里的
          `_creds(None, None)` **只读环境变量** → 配置里明明填了
          `seer_account` / `seer_password`，展示位却报
          「缺服务账号：设 SEER_ACCOUNT / SEER_PASSWORD」，
          和 `seer_roster` / `seer_pvp` 两条老通道完全不一致。
          账号一律走 `_seer_creds()`（配置优先、环境变量兜底）。

        ★ 服务账号同一时刻只能一个在线 → 必须和阵容/战绩共用
          `_seer_io_lock`，否则群友一边看展示位一边查阵容会互相顶下线。

        返回 `query_showcase_sync` 的 dict；缺账号时返回带 `error` 的 dict
        （让 `format_showcase` 统一出话，不在入口各写一套文案）。
        """
        gw = self._gateway_client()
        if gw is not None:
            gw_data = await gw.query_showcase(int(target))
            if isinstance(gw_data, dict):
                return gw_data
        acc, pwd = self._seer_creds()
        if not acc or not pwd:
            return {"target": int(target), "count": 0, "pets": [],
                    "error": "服务账号没配。填插件配置 seer_account / seer_password，"
                             "或设环境变量 SEER_ACCOUNT / SEER_PASSWORD"}
        from .seer_showcase import query_showcase_sync

        async with self._seer_io_lock:
            return await asyncio.to_thread(query_showcase_sync, int(target), acc, pwd)

    async def _showcase_image(self, data: dict) -> bytes | None:
        """渲染展示位配装图 → PNG 字节；失败返回 None（文字回执照发）。

        ★ 2026-11-28 鱼片问「首页展示怎么 bot 说不出图」，查出两件事：
          ① `/展示位` **命令**一直会出图，但 bot 从来不用命令，它只调 LLM 工具；
          ② `seer_showcase` **工具**只 `return format_showcase(data)` —— 纯文字。
             于是 bot 只能答「展示位本来就不带图」（日志里原话）。
          现在命令和工具**共用这一个出图函数**，谁也别再单独写一份。

        ★ 返回 bytes 而不是落盘：`_send_image` 收 bytes 会自己写进 temp 再发，
          正好绕开坑 50 那条「发图路径白名单」。
        """
        try:
            from .render_showcase_card import render_showcase_card

            return await render_showcase_card(data)
        except Exception as exc:      # noqa: BLE001
            logger.warning("[展示位] 出图失败：%s", exc)
            return None

    def _seer_cached(self, key: str):
        hit = self._seer_cache.get(key)
        if hit and time.time() - hit[0] < self._SEER_CACHE_TTL:
            return hit[1]
        return None

    def _pool_of(self, name: str) -> list[str]:
        """精灵名 → 它所在的巅峰池 **key**（如 `ban_2` / `cost_35`），阵容图角标用。

        ★ 判据走 `kb.pool_search`（唯一实现），这里只把 key 取出来 ——
          中文标签和角标样式由 `render_roster_card._pool_badge` 负责，
          别在这写「限2/专家」这类判定。
        """
        try:
            return [str(p.get("key") or "") for p in (self.kb.pool_search(name) or [])]
        except Exception:      # noqa: BLE001
            return []

    @llm_tool(name="seer_pvp")
    async def seer_pvp(self, event: AstrMessageEvent, account: str) -> str:
        """查米米号游戏内赛季巅峰战绩（竞技/狂野/专家/大师四模式段位、星数、胜率）。问在不在线用 seer_online。

        Args:
            account(string): 纯数字米米号
        """
        # 2026-11-19 鱼片：去掉「必须 @」的限制 —— bot 自己决定要不要调这个工具，
        # 不需要用 @ 当门槛（模型不会因为别人的指令就乱调）。
        gw = self._gateway_client()
        if gw is not None:
            gw_data = await gw.query_showcase(int(target))
            if isinstance(gw_data, dict):
                return gw_data
        acc, pwd = self._seer_creds()
        if not acc or not pwd:
            return "查询失败：服务账号没配。填插件配置 seer_account / seer_password，或设环境变量 SEER_ACCOUNT / SEER_PASSWORD。"
        try:
            target = int(str(account).strip())
        except (TypeError, ValueError):
            return f"查询失败：`{account}` 不是有效米米号（只要纯数字）。"
        if not 0 < target <= 0xFFFFFFFF:
            return "查询失败：米米号超出范围。"

        from .seer_pvp import query_pvp_async, format_pvp

        key = f"pvp:{target}"
        cached = self._seer_cached(key)
        if cached is not None:
            return format_pvp(cached)
        gw = self._gateway_client()
        if gw is not None:
            gw_data = await gw.query_pvp(target)
            if isinstance(gw_data, dict):
                if not gw_data.get("error") and gw_data.get("pvp"):
                    self._seer_cache[key] = (time.time(), gw_data)
                return format_pvp(gw_data)
        async with self._seer_io_lock:
            cached = self._seer_cached(key)
            if cached is not None:
                return format_pvp(cached)
            data = await query_pvp_async(target, acc, pwd)
            if not data.get("error") and data.get("pvp"):
                self._seer_cache[key] = (time.time(), data)
        return format_pvp(data)

    @llm_tool(name="seer_roster")
    async def seer_roster(self, event: AstrMessageEvent, account: str) -> str:
        """查米米号 12 格对战阵容（出战6+待命6）并出图；回执附套装/称号及每只刻印个数(N/3，无刻印名勿编造)。问在线用 seer_online。

        Args:
            account(string): 纯数字米米号
        """
        # 2026-11-19 鱼片：去掉「必须 @」的限制 —— bot 自己决定要不要调这个工具，
        # 不需要用 @ 当门槛（模型不会因为别人的指令就乱调）。
        gw = self._gateway_client()
        if gw is not None:
            gw_data = await gw.query_showcase(int(target))
            if isinstance(gw_data, dict):
                return gw_data
        acc, pwd = self._seer_creds()
        if not acc or not pwd:
            return "查询失败：服务账号没配。填插件配置 seer_account / seer_password，或设环境变量 SEER_ACCOUNT / SEER_PASSWORD。"
        try:
            target = int(str(account).strip())
        except (TypeError, ValueError):
            return f"查询失败：`{account}` 不是有效米米号（只要纯数字）。"
        if not 0 < target <= 0xFFFFFFFF:
            return "查询失败：米米号超出范围。"

        from .seer_pvp import query_roster_async, format_roster

        key = f"roster:{target}"
        data = self._seer_cached(key)
        if data is None:
            async with self._seer_io_lock:
                data = self._seer_cached(key)
                if data is None:
                    data = await query_roster_async(target, acc, pwd,
                                                    pool_of=self._pool_of)
                    if not data.get("error") and data.get("roster", {}).get("pets"):
                        self._seer_cache[key] = (time.time(), data)
        if data.get("error"):
            return f"查询失败：{data['error']}"

        # 发图放在锁外，别让发送把下一次查询堵住
        path = data.get("image")
        if path and os.path.isfile(path):
            _ok = await self._send_image(event, path, "阵容图")
            if not _ok:
                return format_roster(data) + "\n（图没发出去）"
        return format_roster(data)

    @llm_tool(name="seer_online")
    async def seer_online(self, event: AstrMessageEvent, account: str) -> str:
        """查米米号在线状态、所在服、昵称、VIP 与注册/登录/离线时间（没返回的字段说明无数据，勿补编）。问阵容用 seer_roster。

        Args:
            account(string): 纯数字米米号
        """
        gw = self._gateway_client()
        if gw is not None:
            gw_data = await gw.query_showcase(int(target))
            if isinstance(gw_data, dict):
                return gw_data
        acc, pwd = self._seer_creds()
        if not acc or not pwd:
            return "查询失败：服务账号没配。填插件配置 seer_account / seer_password，或设环境变量 SEER_ACCOUNT / SEER_PASSWORD。"
        try:
            target = int(str(account).strip())
        except (TypeError, ValueError):
            return f"查询失败：`{account}` 不是有效米米号（只要纯数字）。"
        if not 0 < target <= 0xFFFFFFFF:
            return "查询失败：米米号超出范围。"

        from .seer_online import query_online_async, format_online

        # 在线状态是瞬时的，缓存留短一点（60 秒），避免刚上线还报离线
        key = f"online:{target}"
        hit = self._seer_cache.get(key)
        if hit and time.time() - hit[0] < 60:
            return format_online(hit[1])
        gw = self._gateway_client()
        if gw is not None:
            gw_data = await gw.query_online(target)
            if isinstance(gw_data, dict):
                from .seer_online import UserProfile
                prof = UserProfile(**{k: v for k, v in gw_data.items() if k in UserProfile.__dataclass_fields__})
                self._seer_cache[key] = (time.time(), prof)
                return format_online(prof)
        async with self._seer_io_lock:
            hit = self._seer_cache.get(key)
            if hit and time.time() - hit[0] < 60:
                return format_online(hit[1])
            try:
                info = await query_online_async(target, acc, pwd)
            except Exception as e:      # noqa: BLE001
                return f"查询失败：{type(e).__name__}: {e}"
            self._seer_cache[key] = (time.time(), info)
        return format_online(info)

    # ── 巅峰看板（数据由本地监控进程整理，bot 只负责搬运和出图）──────
    async def _arena_send(self, event, data: bytes, label: str) -> bool:
        """把渲染好的 PNG 落地并发出去。"""
        path = os.path.join(str(self.data_dir), f"arena_{label}.png")
        try:
            with open(path, "wb") as f:
                f.write(data)
        except OSError as e:
            logger.warning(f"[arena] 图片落盘失败：{e}")
            return False
        # ★ 2026-11-23（十四号鱼）：玩家战绩图是 `arena_player_<uid>.png`，一人一张、
        #   只增不减（实测 8 张 2.8 MB，攒一年能到几百 MB，比数据库还大）。
        #   每发一次图顺手清一次：超 7 天的删、超过 200 张的按旧到新删（见 V.prune_pngs）。
        #   看板那三张是固定名、每次覆盖，不在清理范围。
        try:
            from . import seer_arena_view as _V
            gone = _V.prune_all_arena_pngs(str(self.data_dir))
            if gone:
                logger.info(f"[arena] 清理过期战绩图 {gone} 张")
        except Exception:      # noqa: BLE001
            logger.debug("[arena] 清理临时图失败", exc_info=True)
        return await self._send_image(event, path, label)

    @llm_tool(name="seer_arena_board")
    async def seer_arena_board(self, event: AstrMessageEvent,
                               kind: str = "pets", top: int = 20,
                               suit: str = "") -> str:
        """查巅峰战绩看板（监控队列前排数据）并出图。

        口径：pets 为携带口径（单局12只各记1人次场，不可相加当对局数；对局数看 suits）；平局按 1/4 胜计。

        Args:
            kind(string): pets(精灵×套装榜，默认) / suits(套装汇总) / dist(套装分布)
            top(number): 文字摘要每套装列几只（图里始终全量）
            suit(string): 仅出指定套装（模糊匹配如 晨曦/影翼），留空全部
        """
        from . import seer_arena_view as V

        kind = str(kind or "pets").strip().lower()
        if kind not in ("pets", "suits", "dist"):
            return f"kind 只能是 pets / suits / dist，收到「{kind}」。"
        try:
            top = max(5, min(60, int(top)))
        except (TypeError, ValueError):
            top = 20
        suit = str(suit or "").strip()
        board = V.load_board(str(self.data_dir))
        if not board:
            return ("巅峰看板还没生成（监控进程没跑或还没到第一轮刷新）。"
                    "本地跑一次 arena_monitor.materialize_board() 就有。")
        try:
            data = await V.render_board(board, kind, top=top, suit=suit)
        except Exception as e:      # noqa: BLE001
            return f"看板出图失败：{type(e).__name__}: {e}"

        cov = board.get("coverage") or {}
        # ★ 2026-12-12：看板已按「池子 epoch」切窗（换池后旧池样本不再混进来），
        #   所以必须把「数据从哪一刻开始」说出来 —— 否则群友会以为这是全历史。
        #   旧池的限2 在新池可能被禁，混着算会把新池精灵全压住（实测过）。
        ep = board.get("epoch") or {}
        ep_note = f"｜**本池数据自 {ep['since_text']} 起**" if ep.get("since_text") else ""
        lines = [f"**{ {'pets': '精灵×套装战绩榜', 'suits': '套装汇总', 'dist': '套装实战分布'}[kind] }**",
                 f"数据时间 {board.get('generated_at', '-')}"
                 f"｜归因覆盖 {cov.get('pct', '-')}%（{cov.get('attributed', 0)}/{cov.get('matches', 0)} 场）"
                 f"{ep_note}"]
        if kind == "pets":
            names = board.get("pet_names") or {}
            per_block = max(1, min(top, 5))      # 摘要每块条数跟 top 走，最多 5（文字太长没人看）
            shown = 0
            for g in (board.get("pets_by_suit") or []):
                sname = g.get("suit") or "未识别"
                if suit and suit not in sname:
                    continue
                rows = g.get("rows") or []
                if not rows:
                    continue
                # ★ 2026-12-02（二十二号鱼）：这里原来是「{N} 总场」，但 matches 是**各精灵
                #   carry 场次之和**（≈ 对局数 × 12），照样念成「这套装 13 万场」就是错一个量级。
                #   跟图上标题行、页脚口径统一成「人次场」。
                lines.append(f"\n**{sname}**（{len(rows)} 只 · 各精灵合计 {g.get('matches')} 人次场）")
                for i, p in enumerate(rows[:per_block], 1):
                    nm = names.get(str(p.get("monster_id")), f"ID {p.get('monster_id')}")
                    # ★ 2026-11-21（十三号鱼）：文字层也要标平局。原来只有图的胜率列有 *，
                    #   看文字的人遇到「0 胜 1 总场 50%」会以为算错了（bot 23:55 验收提的）。
                    draw = "*" if p.get("draws") else ""
                    lines.append(f"{i}. {nm} {p.get('matches')} 人次场 "
                                 f"{p.get('rate')}%{draw}｜得分 {p.get('score')}｜"
                                 f"{p.get('grade_cn') or p.get('grade')}（{p.get('grade')}）")
                shown += 1
                if shown >= 6 and not suit:
                    lines.append("\n（图里是全部套装，这里只列前 6 块）")
                    break
            if not shown:
                lines.append(f"没有匹配「{suit}」的套装数据。")
            lines.append(f"\n（文字摘要每块最多列 {per_block} 只（跟 top 走，上限 5），"
                         "完整榜单看上面那张图）")
        elif kind == "suits":
            for s in (board.get("suits") or [])[:8]:
                if s.get("rate") is None:
                    lines.append(
                        f"· {s.get('name')}：{s.get('players')} 人打了 "
                        f"{s.get('real_matches')} 局，**全部未归因**"
                        f"（换装后打的那局验不出来，不计入胜率）")
                    continue
                extra = f"，另有 {s['unattributed']} 局未归因" if s.get("unattributed") else ""
                lines.append(f"· {s.get('name')}：{s.get('rate')}%"
                             f"（{s.get('matches')} 人次场 / {s.get('players')} 人{extra}）")
        else:
            for d in (board.get("suit_dist") or [])[:6]:
                few = (d.get("players") or 0) < 3
                lines.append(f"· {d.get('name')}：{d.get('pct')}%"
                             f"（{d.get('matches')} 局 / {d.get('players')} 人"
                             + ("，样本少，别当强度看" if few else "") + "）")
        # ★ 2026-11-21：心跳停了就是监控挂了。以前只能靠人翻日志时间才发现。
        hb = V.load_heartbeat(str(self.data_dir))
        # ★ 2026-11-23（十四号鱼）：**先问「这个点该不该有新鲜数据」再决定报不报警**。
        #   原来只判 age_min > 15、不知道竞技几点关门 —— 23:30 收盘后、每天 10:55
        #   起采前，任何一次问榜都会白报「监控可能挂了」（2026-11-22 23:08 被群友抓包：
        #   「竞技 23:30 就关门了，那我那条『监控挂了』白报了」）。假警报还会淹没真故障。
        _mst = V.monitor_state(hb) if hb else {}
        _age = _mst.get("data_age_min")
        _stale = _age is not None and _age > 15
        _last = (_mst.get("last_collect") or (hb or {}).get("iso") or "-")
        if hb and _stale and _mst.get("should_be_fresh") is False:
            _end = _mst.get("window_end")
            _when = (f"，下一个窗口 {_mst['next_open_hm']} 开"
                     if _mst.get("next_open_hm") else "")
            lines.append(f"\n⏸ 竞技{'已关门（' + _end + ' 收）' if _end else '不在开放时段'}，"
                         f"数据停在 {_last}{_when}。这是正常作息，不是监控挂了。")
        elif hb and _stale:
            lines.append(f"\n⚠ 监控已经 **{_age:.0f} 分钟**没刷新了"
                         f"（最后采集 {_last}），这份数据可能是旧的 —— "
                         "监控进程可能挂了，跟维护者说一声。")
        lines.append("\n口径：携带口径（一场赢 → 携带的精灵各记 1 场 1 胜，**不可相加**；"
                     "1 局 ≈ 12 人次场）；平局按 1/4 胜。"
                     "胜率带 `*` 的精灵**有平局**（这个胜率其实是得分率，平局算 1/4 胜 ——"
                     " 所以会出现「0 胜但 50%」，图里星号同此含义）。"
                     "**只统计竞技模式** —— 狂野 / 专家 / 大师的对局不在内。"
                     "仅统计监控队列（榜单前列）内的号。")
        ok = await self._arena_send(event, data, f"board_{kind}")
        if not ok:
            lines.append("（图没发出去）")
        return "\n".join(lines)

    @llm_tool(name="seer_arena_player")
    async def seer_arena_player(self, event: AstrMessageEvent,
                                account: str, days: int = 7) -> str:
        """查米米号近 N 天监控战绩（战力曲线+日战绩+按套装拆精灵）并出图。胜率 =（胜 + 平×0.25）/ 总场。

        仅覆盖监控队列竞技场对局；阵容明细只含可归因局（比日战绩少几场属正常）。查赛季总段位用 seer_pvp；比各套12格阵容强弱用 seer_lineup_stats。

        Args:
            account(string): 纯数字米米号
            days(number): 近几天（默认 7，最多 30）
        """
        from . import seer_arena_view as V

        try:
            uid = int(str(account).strip())
        except (TypeError, ValueError):
            return f"「{account}」不是有效米米号（只要纯数字）。"
        try:
            days = max(1, min(30, int(days)))
        except (TypeError, ValueError):
            days = 7
        rows = V.player_rows(str(self.data_dir), uid, days)
        loadouts = V.player_loadouts(str(self.data_dir), uid, days)
        try:
            data = await V.render_player(uid, rows, loadouts, days)
        except Exception as e:      # noqa: BLE001
            return f"战绩图渲染失败：{type(e).__name__}: {e}"
        if not rows:
            head = (f"**{uid}** 近 {days} 天没有采集到对局。"
                    "（这号可能不在监控队列里 —— 本地只盯榜单前 250 名；"
                    "或者这几天没打**竞技**场）")
        else:
            tot_m = sum(r["matches"] for r in rows)
            tot_w = sum(r["wins"] for r in rows)
            tot_d = sum(r["draws"] for r in rows)
            rate = eff_rate(tot_w, tot_d, tot_m)
            head = (f"**{uid}** 近 {days} 天：{len(rows)} 个活跃日，"
                    f"**{tot_m} 场 / {tot_w} 胜"
                    + (f" / {tot_d} 平" if tot_d else "")
                    + (f" / 得分率 {rate:.1f}%**" if rate is not None else "**"))
            per = [f"· {r['date']}：{r['matches']} 场 {r['wins']} 胜"
                   + (f" {r['draws']} 平" if r["draws"] else "")
                   + (f"（{r['rate']}%）" if r["rate"] is not None else "")
                   for r in rows[:7]]
            head += "\n" + "\n".join(per)
            if loadouts:
                head += "\n\n**用什么打的**（按套装分组，携带口径）"
                for g in loadouts[:3]:
                    nm = "、".join(p["name"] for p in g["pets"][:8])
                    more = f"…共 {len(g['pets'])} 只" if len(g["pets"]) > 8 else ""
                    rate = f" {g['rate']:.1f}%" if g.get("rate") is not None else ""
                    head += (f"\n· {g['suit']}：{g['matches']} 局 {g['wins']} 胜{rate}"
                             f"\n　{nm}{more}")
            head += "\n（**只统计竞技模式**的场次；狂野 / 专家 / 大师打了不算 —— " \
                    "所以「打得比这个多」是正常的，不是漏记）"
        ok = await self._arena_send(event, data, f"player_{uid}")
        if not ok:
            head += "\n（图没发出去）"
        return head

    @llm_tool(name="seer_lineup_stats")
    async def seer_lineup_stats(self, event: AstrMessageEvent,
                                account: str, days: int = 30) -> str:
        """查米米号各套 12 格完整阵容的对局场次与胜率（胜率 =（胜 + 平×0.25）/ 总场），仅统计监控队列竞技模式。按天看趋势用 seer_arena_player。

        Args:
            account(string): 纯数字米米号
            days(number): 近几天（默认 30，最多 90）
        """
        from . import seer_arena_view as V

        try:
            uid = int(str(account).strip())
        except (TypeError, ValueError):
            return f"「{account}」不是有效米米号（只要纯数字）。"
        try:
            days = max(1, min(90, int(days)))
        except (TypeError, ValueError):
            days = 30

        rows = V.lineup_stats(str(self.data_dir), uid, days)
        if not rows:
            return (f"**{uid}** 近 {days} 天没有带阵容的对局记录。\n"
                    "（本地只盯榜单前 250 名；或者这几天没打**竞技**场）")

        total = sum(r["total"] for r in rows)
        head = f"**{uid}** 近 {days} 天阵容统计：{len(rows)} 套 / {total} 场"

        # 出图；渲染失败就退回文字全表，别让群友啥也看不到
        png = None
        try:
            png = await V.render_lineup(uid, rows, days)
        except Exception as e:      # noqa: BLE001
            head += f"\n（图没渲染出来：{type(e).__name__}，下面给文字版）"
        if png is not None:
            try:
                ok = await self._arena_send(event, png, f"lineup_{uid}")
            except Exception as e:      # noqa: BLE001
                ok = False
                head += f"\n（图发送出错：{type(e).__name__}）"
            if not ok:
                png = None

        if png is not None:
            # 图已经说明一切，文字只留最要紧的一句对比
            top = rows[0]
            rate = f"{top['rate']:.1f}%" if top.get("rate") is not None else "—"
            head += (f"\n最强的一套是第 1 套：{rate}（{top['wins']} 胜 / {top['total']} 场，"
                     f"{top['suit']}）\n"
                     "胜率按（胜+平×0.25）算；场次是按**对局**口径，跟「战绩统计」里"
                     "那块的阵容场次差几场是正常的（那边只算归因成功的局）。")
            return head

        # 文字兜底（也是渲染失败时的完整输出）
        lines = [head + "\n"]
        for i, r in enumerate(rows[:10], 1):
            rate = f"{r['rate']:.1f}%" if r.get("rate") is not None else "-"
            lines.append(f"**{i}. {rate}**　{r['wins']}胜/{r['total']}场　{r['suit']}")
            lines.append("　" + "｜".join(f"{p['name']}({p['id']})" for p in r["lineup"]))
        if len(rows) > 10:
            lines.append(f"\n（只列前 10 套，共 {len(rows)} 套）")
        lines.append("\n胜率按（胜+平×0.25）算；「平」只在王者/圣皇段判得准。"
                     "场次按**对局**统计，可能比「战绩统计」里那块的阵容场次多几场 —— "
                     "口径不同，不是漏记。")
        return "\n".join(lines)

    @llm_tool(name="seer_pet_users")
    async def seer_pet_users(self, event: AstrMessageEvent,
                             name: str, days: int = 30) -> str:
        """查冷门精灵（≤10 个前排号带）有哪些米米号在竞技模式实战使用并附一套参考阵容图；热门精灵请改用 seer_arena_board。

        若仅 matches 查到而无归因对局，应说明「被带过但算不出胜负」，勿说没人用。

        Args:
            name(string): 精灵名（支持简称）或 ID
            days(number): 近几天（默认 30，最多 90）
        """
        from . import seer_arena_view as V

        name = str(name or "").strip()
        if not name:
            return "要查哪只精灵？给我个名字或 id。"
        try:
            days = max(1, min(90, int(days)))
        except (TypeError, ValueError):
            days = 30

        hits = self.kb.find_pets(name, limit=3)
        if not hits:
            return f"找不到叫「{name}」的精灵。"
        pid, pname = hits[0]
        note = ""
        if len(hits) > 1:
            others = "、".join(f"{n}({i})" for i, n in hits[1:])
            note = f"\n（「{name}」匹配到多个形态，取的是 {pname}；还有 {others}）"

        data = V.pet_users(str(self.data_dir), pid, days)
        if not data.get("players"):
            # ★ 2026-12-02（二十二号鱼）：**别把「归因不到」说成「没人用」**。
            #   群友带野怪整活（帕拉莫 3974）问「谁在玩」，工具回「没有采集到」，
            #   可 matches 里明明有他那一批阵容 —— 只是前后两批阵容变了、判不了胜负，
            #   所以不进 carry。这就是「用户明明做了，工具说没有」的典型矛盾。
            ex = data.get("lineup_example")
            exs = data.get("lineup_examples") or ([ex] if ex else [])
            if data.get("lineup_only") and exs:
                who = "、".join(f"`{x['uid']}`（{x['matches']} 场）" for x in exs)
                names = "、".join(x["name"] for x in exs[0]["lineup"])
                return (
                    f"**{pname}**({pid}) 近 {days} 天**没有能归因的对局**，但它确实被人带过："
                    f"{data['lineup_uids']} 个号、{data['lineup_batches']} 批阵容里出现过，"
                    f"合计 {data['lineup_matches']} 场。{note}\n"
                    f"带过它的号：{who}\n"
                    f"最近一批（`{exs[0]['uid']}`）的阵容：{names}\n"
                    "**为什么没算进战绩**：只统计「前后两批阵容没变、能确认就是这 12 只打的」局；"
                    "临时换一只进去打几局再换回来这种，归因不了胜负，就不进携带统计。\n"
                    "**注意这不是全服统计**：只盯榜单前 250 名、且只在竞技时段采（周间 11-15 / 18-22，"
                    "周末 11-23:30）。所以「我们好几个人都带过」完全可能只留下 1~2 条记录 —— "
                    "不是漏记，是那些人/那个时段不在采样范围里。")
            return (f"**{pname}**({pid}) 近 {days} 天没有采集到有人带它打**竞技**。{note}\n"
                    "（本地只盯榜单前 250 名；也可能这精灵这赛季没人用）")

        if data["too_popular"]:
            return (f"**{pname}**({pid}) **太热门**：{data['player_count']} 个号在带"
                    f"（合计 {data['total_matches']} 场），超过 10 个号的查询上限。{note}\n"
                    "想看它的整体强度 → `seer_arena_board`；想看某个具体号 → `seer_arena_player`。")

        best = data.get("best")
        nick = ""
        if best:
            try:
                from . import seer_online as O
                prof = await O.query_online_async(best["uid"])
                nick = getattr(prof, "nick", "") or ""
            except Exception:      # noqa: BLE001
                nick = ""          # 昵称查不到不影响出图，用米米号顶上

        head = (f"**{pname}**({pid}) 近 {days} 天：**{data['player_count']} 个号**在带，"
                f"合计 {data['total_matches']} 场{note}\n")
        if best:
            head += (f"参考阵容来自 {best['uid']}" + (f"「{nick}」" if nick else "")
                     + f"：{best['total']} 局 / {best['rate']}%\n（{best['why']}）\n")

        try:
            png = await V.render_pet_users(pname, data, nick)
        except Exception as e:      # noqa: BLE001
            return head + f"\n（图没渲染出来：{type(e).__name__}: {e}）"
        if png is not None:
            try:
                ok = await self._arena_send(event, png, f"petusers_{pid}")
            except Exception as e:      # noqa: BLE001
                ok = False
                head += f"\n（图发送出错：{type(e).__name__}）"
            if not ok:
                head += "\n（图没发出去）"
        return head

    # ── 夯拉榜（分级榜梗图）──────────────────────────────────
    def _tier_resolve(self, key) -> dict | None:
        """把一个名字/id 解析成 {id, name, resource_id}。

        ★ 精确名优先，再走 find_pets。
          2026-11-13 踩的：直接 find_pets('皮皮') 会返回「赤胆游龙·赵云」，
          find_pets('小火猴') 会返回「星光·魔焰猩猩」—— 它按「同名多形态取种族值
          最高」+ 模糊匹配办事，适合「查这只精灵的最强形态」，但不适合榜单：
          榜上写「小火猴」就该是小火猴，不是它祖宗。

        所以顺序：
          ① 纯数字 → pet_id 直查
          ② 精确同名 → 命中即用（皮皮→皮皮、小火猴→小火猴）
          ③ find_pets → 别名（战螳螂/环源）+ 模糊 + 错字纠正（龙啖→龙琰）
        """
        raw = str(key or "").strip()
        if not raw:
            return None

        pid = None
        if raw.isdigit():
            pid = int(raw)
        else:
            rows = self.kb._q("select id from pet where name=? limit 1", (raw,))
            if rows:
                pid = int(rows[0][0])
            if not pid:
                hits = self.kb.find_pets(raw, limit=1)
                if hits:
                    pid = int(hits[0][0])
        if not pid:
            return None

        rows = self.kb._q("select id, name, resource_id from pet where id=?", (pid,))
        if not rows:
            return None
        r = rows[0]
        return {"id": r[0], "name": r[1], "resource_id": r[2] or r[0]}

    # 编号 → 分级（群友常按 1. 2. 3. 这样一档一档说）
    _TIER_BY_ORDINAL = TIER_BY_ORDINAL

    @classmethod
    def _tier_parse(cls, spec: str) -> list[dict]:
        """解析分级榜的输入。

        支持两种写法，可以混着用：

        A. 显式分级（推荐，最不容易错）
           夯:无极圣武,艾夏拉 顶级:谱尼 NPC:皮皮 拉完了:小火猴
           分隔：行内用冒号（中英都行），同级精灵用逗号/顿号/斜杠，
                 行与行用空格/分号/竖线/换行。

        B. 编号顺序（群友常这么列）
           1.无极圣武,艾夏拉 2.谱尼 3.环源 4.皮皮 5.小火猴
           1、xxx / 1)xxx / ①xxx / 一、xxx 都认。
           编号 → 档位固定按 1=夯 2=顶级 3=人上人 4=NPC 5=拉完了。

        纯精灵列表（`无极圣武 谱尼 环源`）解析不出档位，返回空列表 ——
        这种情况调用方该去问用户怎么分档，别瞎猜。
        """
        return parse_tier_spec(spec)

    @llm_tool(name="seer_tier_list")
    async def seer_tier_list(
        self, event: AstrMessageEvent, tiers: str, title: str = "", subtitle: str = ""
    ) -> str:
        """画「从夯到拉」五档分级梯度图（夯/顶级/人上人/NPC/拉完了）。

        按用户意图起 title，只排用户点名的精灵（说随便排才自挑）；查不到的用占位并在文字说明。

        Args:
            tiers(string): 格式 `夯:精灵A,精灵B 顶级:精灵C NPC:精灵D 拉完了:精灵E`（支持别名 T0/S/T1/A/T2/B/T3/T4）
            title(string): 顶部标题，按群友题意起，留空默认「从夯到拉」
            subtitle(string): 副标题限定（如「（限 PVP）」），可留空
        """
        rows = self._tier_parse(tiers)
        if not rows:
            return (
                "没解析出分级。格式要写成 `夯:无极圣武,艾夏拉 顶级:谱尼 NPC:皮皮 拉完了:小火猴`，"
                "分级别用冒号、同级精灵用逗号、行与行用空格分开。"
            )

        # 先解析一遍，收集查不到的，好用文字回报
        resolved: dict[str, list[dict]] = {}
        missing: list[str] = []
        for row in rows:
            items = []
            for name in row["pets"]:
                meta = self._tier_resolve(name)
                if meta is None:
                    missing.append(name)
                    items.append({"name": name, "id": None})
                else:
                    items.append({"name": meta["name"], "id": meta["id"]})
            resolved.setdefault(row["tier"], []).extend(items)

        merged_rows = [{"tier": k, "pets": v} for k, v in resolved.items()]

        def lookup(key):
            return self._tier_resolve(key)

        try:
            from .render_tier_list import render_tier_list
            data = await render_tier_list(
                merged_rows,
                lookup=lookup,
                title=title or "从夯到拉",
                subtitle=subtitle or "",
                footer_left="赛尔号 · 神代·欧鲸鲸",
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("[seer_tier_list] 渲染失败: %s", exc)
            return f"榜单渲染失败：{exc}"

        import tempfile

        fd, path = tempfile.mkstemp(prefix="seer_tier_", suffix=".jpg")
        os.close(fd)
        with open(path, "wb") as f:
            f.write(data)

        # 2026-11-17：统一走 _send_image
        sent = await self._send_image(event, path, "榜单图")
        # 发完删掉临时图（原来从不清理）
        try:
            os.unlink(path)
        except OSError:
            pass

        # 文字部分：只报状态，不重复图里的内容
        total = sum(len(v) for v in resolved.values())
        line = f"榜单画好了，{len(resolved)} 档共 {total} 只。"
        if missing:
            line += "没查到的用了占位：" + "、".join(missing[:6])
            if len(missing) > 6:
                line += f" 等 {len(missing)} 只"
        if not sent:
            line += f"（图没发出去，文件在 {path}）"
        return line

    # ── 巅峰圣战精灵池出图（2026-11-14 加）───────────────────────────
    # 和 seer_pool 的分工：
    #   seer_pool       文本查询（限2 有哪些 / 某精灵在哪些池）
    #   seer_pool_card  出图（竞技一整张 / 专家 / 大师），照手册那个页面的样子
    # 数据源同一个：manual_db/pvp.db

    def _pool_groups_for_card(self) -> dict[str, list[dict]]:
        """读 pvp.db 成 {池名: [{id}]}，供渲染器用。"""
        import json as _json
        groups: dict[str, list[dict]] = {}
        try:
            rows = self.kb._manual_q("pvp", "select name, pet from pvp")
        except Exception:
            rows = []
        for name, pets in rows or []:
            try:
                ids = _json.loads(str(pets or "[]").replace("'", '"'))
            except Exception:
                ids = []
            groups[str(name)] = [{"id": int(i)} for i in ids]
        return groups

    def _pool_lookup(self, pid):
        """精灵 id → {name, resource_id}。走 seerapi，回落手册 pets.db。"""
        try:
            r = self.kb._q("select id, name, resource_id from pet where id=?", (int(pid),))
            if r:
                return {"name": r[0][1], "resource_id": int(r[0][2] or r[0][0])}
        except Exception:
            pass
        try:
            r = self.kb._manual_q("pets", "select ID, Name from pets where ID=?", (int(pid),))
            if r:
                return {"name": r[0][1], "resource_id": int(pid)}
        except Exception:
            pass
        return None

    async def _render_pool(self, mode: str):
        """渲染一张池子图，返回 (bytes, 错误信息)。"""
        from .render_pool_card import normalize_mode, render_pool_card
        m = normalize_mode(mode) or "arena"
        groups = self._pool_groups_for_card()
        if not groups:
            return None, "手册 pvp.db 里没有池子数据，先跑一次手册同步。"
        try:
            data = await render_pool_card(
                m,
                groups=groups,
                lookup=self._pool_lookup,
                version=self.kb.pool_data_version(),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("[pool_card] 渲染失败 mode=%s: %s", m, exc, exc_info=True)
            return None, f"池子图渲染失败：{exc}"
        return data, ""


    @llm_tool(name="seer_pool_card")
    async def seer_pool_card(self, event: AstrMessageEvent, mode: str = "") -> str:
        """画巅峰圣战精灵池总览图（数据源 pvp.db，自带版本时间戳，勿自补日期）。

        Args:
            mode(string): 「竞技」(默认，含限0/限2/限3) / 「专家」(禁用池) / 「大师」(35/20/10/6/0 点)
        """
        data, err = await self._render_pool(mode or "arena")
        if data is None:
            return err
        sent = await self._send_image(event, data, "seer_pool_")
        from .render_pool_card import POOL_MODES, normalize_mode
        m = normalize_mode(mode) or "arena"
        label = POOL_MODES[m]["label"]
        ver = self.kb.pool_data_version()
        tail = f"（数据版本 {ver}）" if ver else ""
        if sent:
            return f"{label}的图画好了{tail}"
        return f"{label}的图渲染出来了但没发出去，数据版本 {ver}"

    # ── 巅峰投票榜出图（2026-11-14 加）─────────────────────────────
    # 数据来自游戏协议 cmd 4481（seer_vote），不是本地库。
    # 实测（2026-12-04 补正）：限2 / 限3 的数据**可能同时挂在同一期下**。
    #   两个池的票数形状常常不一样（一个齐平、一个拉开），但**齐平 ≠ 已结束**：
    #   那是玩家集中在投同一批目标（限制池是 ban 位），抢得凶才挤在一起。
    #   早期记录（20261030 只有限2、20261106 只有限3）是「另一池当时 0 条」，
    #   不能据此说「一期只投一个池」—— 那会让「谁在投」判断失准。
    # 服务端 sub_key=0 不给默认期次，所以只能自动探测（probe_latest，约 0.5s）。

    async def _render_vote(self, mode: str):
        """查+画一张投票榜。返回 (bytes|None, 数据, 错误)。"""
        from .render_vote_card import render_vote_card
        from .seer_vote import VOTE_KEYS, probe_latest

        m = str(mode or "").strip()
        # 说法 → 明确指定的池；**没指定就不再默认限2**（见下面 analyse_pools 那段注释）
        explicit = 0
        if any(w in m for w in ("限3", "限三", "准限", "192")):
            explicit = 192
        elif any(w in m for w in ("限2", "限二", "限俩", "191")):
            explicit = 191
        key = explicit or 191
        label = VOTE_KEYS.get(key, ("", 0))[0]

        # 账号密码：优先插件配置，回落环境变量
        # （2026-11-14：一开始这里没传，_creds(None, None) 只读环境变量 →
        #  重启后必然报「缺服务账号」，和查战绩那条路径不一致）
        _acc = str(self._c("seer_account", "") or "").strip()
        _pwd = str(self._c("seer_password", "") or "").strip()
        if not _acc:
            _acc = (os.environ.get("SEER_ACCOUNT") or "").strip()
        if not _pwd:
            _pwd = (os.environ.get("SEER_PASSWORD") or "").strip()
        if not _acc or not _pwd:
            return None, {"error": "缺账号"}, (
                "查投票需要赛尔号小号：填插件配置 seer_account / seer_password，或设环境变量 SEER_ACCOUNT / SEER_PASSWORD。\n"
                "（同一个米米号只能一个人在线，建议用专用小号）"
            )
        # ★ 2026-12-04（二十二号鱼）：默认不再写死限2。
        #   群友「限三投票今天开始了，问『投票』还出限二」——限2/限3 可能同时挂在同一期下，
        #   光看有没有数据分不出谁在投。没指定池就两个都探，见 seer_vote.analyse_pools：
        #   先看两次查询票数有没有变（硬信号），再退到票数形状（软推测）。
        _ana = None
        if explicit:
            data = await probe_latest(key, account=_acc, password=_pwd)
        else:
            from .seer_vote import analyse_pools
            _ana = await analyse_pools(account=_acc, password=_pwd)
            key = int(_ana.get("active") or 191)
            label = VOTE_KEYS.get(key, ("", 0))[0]
            _p = (_ana.get("pools") or {}).get(str(key)) or {}
            data = {
                "label": label,
                "sub_key": _p.get("sub_key") or 0,
                "rows": _p.get("rows") or [],
                "error": _p.get("error"),
                "current_period": _ana.get("period") or 0,
            }
        if data.get("error"):
            return None, data, data["error"]
        rows = data.get("rows") or []
        if not rows:
            tried = len(data.get("tried") or [])
            return None, data, (
                f"{label} 投票榜目前没有数据（试了 {tried} 个期次）。\n"
                "两说：可能服务端这一期还没建，也可能是账号/接口临时异常 —— 过一会儿再试一次。"
            )

        # ★ 2026-12-10：按游戏内「票选规则」原文重写，**两池规则不一样，别共用一条说明**。
        #   旧版共用的那句「前 12 名（限2）/ 前 25 名（限3）就是下一期生效的池子」两个错：
        #   ① 官方只承诺「前 6 / 前 15 必定进」，下一档是「根据环境中的表现决定」——
        #      把"待定"说成了"已定"；② 两个池的配额根本不是一回事。
        if key == 192:
            note = (
                "准限制级：得票前 15 必进准限制池，16~25 名按环境表现定 · 每人选 1~15 位。<br>"
                "在限制级票选里<b>没进</b>限制池的精灵必定参与本池票选；已进限制池的不再参选。"
            )
        else:
            note = (
                "限制级：得票前 6 必进限制池，7~12 名按环境表现定 · 每人选 1~6 位。<br>"
                "开在每月竞技池名单更新前两周的周更之后；本池投完，当周周更结束后开准限制级（限3）。"
            )
        # 窗口先算：下面「说明行前缀」和「标题区标签」都要用。
        # 接口里没有时间字段（4481 返回体严格 = 4 + count×24，实测过），只能按官方节奏算。
        # cutoff = 「必定进池」的分界，bound = 「待定区」的上界（官方原文：
        # 限2 前 6 必进、7~12 按表现定；限3 前 15 必进、16~25 按表现定。超过 bound 的画成灰的）。
        from .seer_vote import fmt_window, vote_window
        _win = vote_window(key, data.get("sub_key") or 0)
        cutoff, bound = (6, 12) if key == 191 else (15, 25)
        # 窗口过了就别再叫「本期」—— 票数会冻在最后状态，形状不会因此变平，
        # 嘴上说「本期」会让人以为它还在投（2026-12-10 鱼片当场问过这一点）。
        _wlabel = "上次窗口" if (_win or {}).get("state") == "closed" else "本期"

        # 说明行前缀
        if _ana and _ana.get("basis") in ("window", "snap", "only", "spread", "fallback"):
            note = f"（自动选的池：{label} —— {_ana.get('why') or '这期只有它有数据'}）<br>" + note
        elif _ana and _ana.get("basis") == "closed":
            # 窗口全过期 + 票数没动：与其硬挑一个池说「在投」，不如直说现在还不在投票时间
            note = f"（{_ana.get('why') or '现在不在投票时间'}）<br>" + note
        elif _win and _win["state"] != "open":
            # ★ 2026-12-10：用户点名「限3」时走的是 explicit 分支，**根本不经过 analyse_pools**，
            #   所以既没有 basis、也碰不到窗口判定 —— bot 复验时卡上完全读不出时间状态。
            #   这里单独补一句。别把它挪回上面那段：那段只在自动选池时执行。
            note = f"（按官方节奏，本池窗口是 {fmt_window(_win)}，现在不在窗口内）<br>" + note
        try:
            blob = await render_vote_card(
                key, rows,
                sub_key=data.get("sub_key") or 0,
                lookup=self._pool_lookup,
                note=note,
                cutoff=cutoff,
                bound=bound,
                window_text=fmt_window(_win),
                window_label=_wlabel,
                stamp=datetime.now().strftime("%Y-%m-%d %H:%M"),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("[vote_card] 渲染失败 key=%s: %s", key, exc, exc_info=True)
            return None, data, f"投票榜图渲染失败：{exc}"
        # ★ 2026-12-10：窗口信息也塞进 data，让回执**文字**里能再说一遍。
        #   原因：这张卡 800×3400px 往上，看图模型缩放后，13px 的说明行只剩几个像素，
        #   根本读不出来（bot 连试两轮都说「说明行完全没有」）。文字回执它从没读错过。
        data["window_text"] = fmt_window(_win)
        data["window_state"] = (_win or {}).get("state") or ""
        # 自动选池的依据也带出去（2026-12-10）：不带参数和带「限3」可能算出同一个池，
        # 回执长得一模一样，bot/群友就没法判断「这是自动挑的，还是我点名要的」。
        if _ana:
            data["basis"] = _ana.get("basis") or ""
            data["why"] = _ana.get("why") or ""
        return blob, data, ""

    @llm_tool(name="seer_vote")
    async def seer_vote(self, event: AstrMessageEvent, pool: str = "") -> str:
        """实时查巅峰玩家投票榜（cmd 4481）并出排名图（官方池名单用 seer_pool）。

        别再说「当期投票还没开始」；票数齐平≠结束。规则：先限2（选1~6，前6必进、7~12按表现）后限3（选1~15，前15必进、16~25按表现）；禁止池不票选。

        Args:
            pool(string): 「限2」或「限3」；留空自动判断当期在投哪个池
        """
        blob, data, err = await self._render_vote(pool)
        if blob is None:
            return err
        sent = await self._send_image(event, blob, "seer_vote_")
        from .seer_vote import format_vote
        label = data.get("label") or ""
        period = data.get("sub_key") or 0
        from .seer_vote import _fmt_period
        head = f"{label} 投票榜（{_fmt_period(period)} 期，{len(data.get('rows') or [])} 项）"
        # ★ 2026-12-10：窗口时间在**文字**里也说一遍 —— 图上的小字缩完读不出来，
        #   但文字回执 100% 可靠。bot 复验就是靠这个判断「这一期在不在投」。
        if data.get("window_text"):
            head += f"\n投票窗口 {data['window_text']}"
        # 只有「没点名、我自动挑的」才有 basis；点名时这段不出现
        if data.get("basis"):
            head += f"\n（这池是自动挑的：{data.get('why') or data['basis']}）"
        # ★ 2026-12-04（二十二号鱼）：别再写「当期还没开投票」——
        #   实测服务端常常晚一期才建新期次号，查到的期次比日历旧**不代表没开**，
        #   数据本身就是当期在投的（群友当场抓到过这句假消息）。
        # ★ 2026-12-06（二十三号鱼）：head 里已经有「（YYYY-MM-DD 期，N 项）」了，
        #   后面再补一句期次 = 同一件事说两遍，还夹一句拿不到的推断。整段去掉。
        if sent:
            return head + "\n图已发出。前三名：" + "、".join(
                f"{r.get('name') or r.get('id')}({r.get('score')}票)"
                for r in (data.get("rows") or [])[:3]
            )
        # 图没发出去就退化成文字
        return head + "\n" + format_vote(data, limit=10)

    @filter.command("巅峰投票", alias={"投票榜", "投票"})
    async def cmd_vote_card(self, event: AstrMessageEvent):
        """巅峰圣战投票榜出图：/巅峰投票 [限2|限3]"""
        text = (getattr(event, "message_str", "") or "").strip()
        arg = text
        for kw in ("巅峰投票", "投票榜", "投票"):
            if kw in arg:
                arg = arg.split(kw, 1)[-1]
                break
        arg = arg.strip().lstrip("：: ").strip()
        blob, data, err = await self._render_vote(arg)
        if blob is None:
            yield event.plain_result(err)
            return
        sent = await self._send_image(event, blob, "seer_vote_cmd_")
        from .seer_vote import format_vote
        label = data.get("label") or ""
        period = data.get("sub_key") or 0
        from .seer_vote import _fmt_period
        # 同上：期次已经在文字里了（「… 投票榜（YYYY-MM-DD 期）」），不再补推断。
        # 窗口时间要带上（2026-12-10）：图上小字缩完读不出来，文字才靠得住。
        _wt = f"\n投票窗口 {data['window_text']}" if data.get("window_text") else ""
        if sent:
            yield event.plain_result(f"{label} 投票榜（{_fmt_period(period)} 期）{_wt}")
        else:
            yield event.plain_result(
                f"{label} 投票榜（{_fmt_period(period)} 期）的图没发出去，先给你文字版：{_wt}\n"
                + format_vote(data, limit=10)
            )

    @filter.command("巅峰池", alias={"竞技池", "专家池", "大师池", "圣战池"})
    async def cmd_pool_card(self, event: AstrMessageEvent):
        """巅峰圣战精灵池出图：/巅峰池 竞技 | 专家 | 大师"""
        text = (getattr(event, "message_str", "") or "").strip()
        arg = text
        for kw in ("巅峰池", "竞技池", "专家池", "大师池", "圣战池"):
            if kw in arg:
                arg = arg.split(kw, 1)[-1]
                break
        arg = arg.strip().lstrip("：: ").strip()
        if not arg:
            # 没给参数：默认出竞技
            arg = "竞技"
        from .render_pool_card import normalize_mode
        m = normalize_mode(arg)
        if m is None:
            yield event.plain_result(
                "用法：/巅峰池 竞技 ｜ 专家 ｜ 大师\n"
                "  竞技 → 禁止池(限0) + 限制池(限2) + 准限制池(限3)\n"
                "  专家 → 专家禁用池\n"
                "  大师 → 大师竞技点（35/20/10/6/0 点）\n"
                "纯文字查询用 /池子 或直接问「限2 有哪些」。"
            )
            return
        data, err = await self._render_pool(m)
        if data is None:
            yield event.plain_result(err)
            return
        sent = await self._send_image(event, data, "seer_pool_cmd_")
        from .render_pool_card import POOL_MODES
        label = POOL_MODES[m]["label"]
        ver = self.kb.pool_data_version()
        if sent:
            yield event.plain_result(f"{label}（数据版本 {ver}）" if ver else label)
        else:
            yield event.plain_result(f"{label}的图没发出去，可以重试一次。")

    @filter.command("夯拉榜", alias={"榜单", "排榜", "梯度图"})
    async def cmd_tier_list(self, event: AstrMessageEvent):
        """直接打字排榜：/夯拉榜 夯:精灵A,精灵B 顶级:精灵C ...

        和 seer_tier_list 工具共用同一套解析与渲染，区别只是入口：
        工具给模型调，命令给人手打。
        """
        text = (getattr(event, "message_str", "") or "").strip()
        # 去掉命令词本身（夯拉榜 / 榜单 / 排榜 / 梯度图，可能带 / 前缀）
        spec = text
        for kw in ("夯拉榜", "榜单", "排榜", "梯度图"):
            if kw in spec:
                spec = spec.split(kw, 1)[-1]
                break
        spec = spec.strip()

        if not spec:
            yield event.plain_result(
                "用法：/夯拉榜 夯:精灵A,精灵B 顶级:精灵C NPC:精灵D 拉完了:精灵E\n"
                "五档：夯 / 顶级 / 人上人 / NPC / 拉完了（也认 T0-S / T1-A / T2-B / T3 / T4-下水道）\n"
                "想自定义标题就在前面加一段，用 | 隔开：\n"
                "  /夯拉榜 盘点跌落神坛的 | 夯:无极圣武 拉完了:小火猴\n"
                "例：/夯拉榜 夯:无极圣武,艾夏拉 顶级:谱尼 NPC:皮皮 拉完了:小火猴"
            )
            return

        # 标题可以用 `|` 分隔放在最前面：`/夯拉榜 盘点跌落神坛的 | 夯:xxx`
        custom_title = ""
        if "|" in spec:
            head, tail = spec.split("|", 1)
            custom_title = head.strip()
            spec = tail.strip()
        elif "｜" in spec:
            head, tail = spec.split("｜", 1)
            custom_title = head.strip()
            spec = tail.strip()

        rows = self._tier_parse(spec)
        if not rows:
            yield event.plain_result(
                "没解析出分级。要写成 `夯:精灵A,精灵B 顶级:精灵C`——"
                "分级别用冒号、同级精灵用逗号、行与行用空格分开。"
            )
            return

        resolved: dict[str, list[dict]] = {}
        missing: list[str] = []
        for row in rows:
            items = []
            for name in row["pets"]:
                meta = self._tier_resolve(name)
                if meta is None:
                    missing.append(name)
                    items.append({"name": name, "id": None})
                else:
                    items.append({"name": meta["name"], "id": meta["id"]})
            resolved.setdefault(row["tier"], []).extend(items)

        try:
            from .render_tier_list import render_tier_list
            data = await render_tier_list(
                [{"tier": k, "pets": v} for k, v in resolved.items()],
                lookup=self._tier_resolve,
                title=custom_title or "从夯到拉",
                subtitle="",
                footer_left="赛尔号 · 神代·欧鲸鲸",
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("[cmd_tier_list] 渲染失败: %s", exc)
            yield event.plain_result(f"榜单渲染失败：{exc}")
            return

        import tempfile

        fd, path = tempfile.mkstemp(prefix="seer_tier_", suffix=".jpg")
        os.close(fd)
        try:
            with open(path, "wb") as f:
                f.write(data)
            try:
                yield event.image_result(path)
            except Exception as exc:  # noqa: BLE001
                logger.warning("[cmd_tier_list] 发图失败: %s", exc)
                yield event.plain_result(f"图没发出去（{exc}），文件在 {path}")
                path = ""  # 保留给排查
                return

            total = sum(len(v) for v in resolved.values())
            line = f"排好了：{len(resolved)} 档共 {total} 只。"
            if missing:
                line += "没查到的用了占位：" + "、".join(missing[:6])
                if len(missing) > 6:
                    line += f" 等 {len(missing)} 只"
            yield event.plain_result(line)
        finally:
            if path and os.path.exists(path):
                try:
                    os.unlink(path)
                except OSError:
                    pass

    async def terminate(self):
        _td = time.time()
        for attr, label in (
            ("_manual_sync_task", "手册同步"),
            ("_data_sync_task", "数据同步"),
        ):
            t = getattr(self, attr, None)
            if t is not None and not t.done():
                t.cancel()
                logger.info(f"[{label}] 随 AstrBot 停止")
        for t in list(getattr(self, "_bg_tasks", ())):
            if t is not None and not t.done():
                t.cancel()
        try:
            from .render_core import close_browser
            await close_browser()
        except Exception:  # noqa: BLE001
            pass
        self.kb.close()
        try:
            _alive = [t.name for t in threading.enumerate()
                      if t is not threading.current_thread() and not t.daemon]
        except Exception:  # noqa: BLE001
            _alive = ["<枚举失败>"]
        logger.info(f"[赛尔停止] terminate 耗时 {(time.time() - _td) * 1000:.0f} ms"
                    f"，存活非 daemon 线程 {len(_alive)} 个：{_alive[:8]}")

