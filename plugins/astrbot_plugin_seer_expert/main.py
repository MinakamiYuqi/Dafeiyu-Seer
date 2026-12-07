"""赛尔知识库插件：把 SeerAPI 本地库变成可调用的工具，查不到就让人补。"""
from __future__ import annotations

import io
import hashlib
import re
import json
import os
import asyncio
import os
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

PLUGIN_NAME = "astrbot_plugin_seer_expert"


# ════════════════════════════════════════════════════════════════════════════
# 文件地图 —— 7580 行，别整读（2026-11-30 二十一号鱼整理）
# ════════════════════════════════════════════════════════════════════════════
#
# 【先看这一行，能省掉 90% 的翻找】
#     grep -n "@llm_tool\|@filter.command" main.py     → 70 个注册点一次看全
#
# 【分段】（只写大致顺序，**行号会漂，别信数字**）
#     1. 启动与基础设施  __init__（AstrBot 生命周期）/ _manual_sync_loop / _data_sync_loop
#                        / 代理探测 / napcat 守护 / 自动登录 / 发图 _send_image
#     2. LLM 工具 ①查询   seer_pet · seer_skill · seer_moveset · seer_set_moveset
#                        · seer_soulmark · seer_mintmark · seer_equip(·compare) · seer_gem
#     3. LLM 工具 ②词条   seer_effect · seer_term · seer_pet_terms · seer_tag · seer_doc
#                        · seer_glossary · seer_rules · seer_pool · seer_remember · seer_ask
#     4. LLM 工具 ③计算   seer_stat · seer_pct · seer_speed · seer_first_move · seer_damage
#                        · seer_recall · seer_mint · seer_config_card · seer_config_tweak
#     5. 命令 @filter     "深挖"(别名 赛尔) · "名词" · "标签" · "池子" · "专栏" · "异常"
#                        · "同步数据" · "深挖开/关"
#     6. 巅峰/榜单        seer_pvp · seer_roster · seer_online · seer_arena_board
#                        · seer_arena_player · seer_tier_list · seer_pool_card · seer_vote
#                        · "巅峰投票" · "巅峰池" · "夯拉榜"
#
# 【★ 为什么不拆成多个文件（2026-11-30 隔壁工作区提过要拆）】
#   34 个 @filter.command + 45 个 @llm_tool **全靠扫描 SeerExpertPlugin 的类成员注册**，
#   挪出类就注册不上；而且挂不上是**静默失败**（坑 49：命令照样能用、工具凭空消失，
#   面板上看着一切正常）。db.py 同理：202 个方法靠 `self.kb.xxx()` 被调用（遍布本文件），
#   只有 mixin 能做到"不改调用点"，而 mixin 之间又共享 self._q / self._manual_q / self._kb
#   这些连接 —— 拆完是隐式依赖，出问题比不拆更难查。
#   结论：**定位置靠 grep + 这份地图，不靠拆文件**。真到"改一次踩一次坑"再动。
# ════════════════════════════════════════════════════════════════════════════


def _parse_span_spec(spec: str, *, lo: int = 1, hi: int = 400,
                      cap: int = 120) -> list[int] | None:
    """把 "20~60" 解析成 [20..60]；单值/空/超限返回 None（表示不枚举）。

    ★ 2026-11-20 加。全库盘点：effect 31「1回合做{0}次攻击」有 303 处实例，
      其中 300 处是区间型、52 种区间（最常见 2~3 共 65 处；大区间如 20~60、
      100~140、1~150 各 1 处）。effect 604「威力随机+连续使用提升」39 处。
      所以连击次数和威力都得能按区间算期望。
    """
    import re as _re2

    t = str(spec or "").strip()
    if not t:
        return None
    m = _re2.fullmatch(r"(\d+)\s*[~\-－—]\s*(\d+)", t)
    if not m:
        return None
    a, b = int(m.group(1)), int(m.group(2))
    if a > b:
        a, b = b, a
    a, b = max(lo, a), min(hi, b)
    n = b - a + 1
    if n <= 1 or n > cap:
        return None
    return list(range(a, b + 1))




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
        here = os.path.dirname(os.path.abspath(__file__))
        # 候补路径：工作目录不同时 get_astrbot_plugin_data_path() 可能指错地方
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
        self.data_dir = os.path.join(get_astrbot_plugin_data_path(), PLUGIN_NAME)
        if not os.path.isdir(self.data_dir):
            os.makedirs(self.data_dir, exist_ok=True)
        self._bg_tasks: set = set()
        # 配置图缓存：会话 key → 上一次生成用的全部参数（供 seer_config_tweak 增量修改）
        self._config_cache: dict[str, dict] = {}
        self.kb = SeerKnowledge(str(seer_path), os.path.join(self.data_dir, "kb.sqlite"))
        _t_kb = time.time()
        self._data_root = get_astrbot_plugin_data_path()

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
            logger.warning(
                f"[赛尔知识库] 没找到 SeerAPI 本地库，尝试过：{candidates}"
            )
        else:
            logger.info(f"[赛尔知识库] 使用数据库：{seer_path}")
        # 代理守护：与 AstrBot 同生共死（不随开机自启）
        try:
            self._proxy_guard_task = asyncio.create_task(self._proxy_guard_loop())
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[代理守护] 启动失败: {exc}")
        try:
            self._platform_guard_task = asyncio.create_task(self._platform_guard_loop())
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[平台守护] 启动失败: {exc}")
        try:
            self._autologin_future = asyncio.create_task(self._autologin_task())
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[自动登录] 启动失败: {exc}")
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
    # ---------------- 代理守护（直连不通时按需拉起 Clash Party） ----------------
    _GUARD_HOST = "oss-us.dimenoss.com"
    _GUARD_PORT = 443
    _PROXY_PORT = 7890
    # ★ 2026-11-23：这里原来写死了本机快捷方式路径（含 Windows 用户名）。
    #   改成环境变量 SEER_PROXY_LAUNCHER（.lnk / .exe 的完整路径）；
    #   留空 = 不做代理守护 —— 别人装上也不会去拉他自己的 Clash。
    _CLASH_LNK = os.environ.get("SEER_PROXY_LAUNCHER", "")

    async def _tcp_ok(self, host: str, port: int, timeout: float = 3.0) -> bool:
        try:
            fut = asyncio.open_connection(host, port)
            reader, writer = await asyncio.wait_for(fut, timeout=timeout)
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass
            return True
        except Exception:  # noqa: BLE001
            return False

    async def _proxy_running(self) -> bool:
        return await self._tcp_ok("127.0.0.1", self._PROXY_PORT, timeout=2.0)

    def _start_clash(self) -> bool:
        try:
            if not os.path.isfile(self._CLASH_LNK):
                return False
            os.startfile(self._CLASH_LNK)  # noqa: S606
            return True
        except Exception:  # noqa: BLE001
            return False

    def _stop_clash(self) -> bool:
        try:
            import subprocess

            done = False
            for name in ("Clash Party.exe", "mihomo.exe"):
                r = subprocess.run(
                    ["taskkill", "/IM", name, "/F"],
                    capture_output=True,
                    timeout=10,
                )
                done = done or (r.returncode == 0)
            return done
        except Exception:  # noqa: BLE001
            return False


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


    # ---------------- 启动时自动登录 NapCat（账号密码） ----------------
    # 个人部署配置，不进仓库。需要时用环境变量给：
    #   NAPCAT_UIN           QQ 号
    #   NAPCAT_PWD_MD5_FILE  密码 md5 缓存文件路径
    #   NAPCAT_WEBUI_CFG     WebUI 配置文件路径
    # 未设置时自动登录不可用（autologin_enable 本来就默认 false）
    _AUTO_UIN = os.environ.get("NAPCAT_UIN", "")
    _PWD_MD5_FILE = os.environ.get("NAPCAT_PWD_MD5_FILE", "")
    _WEBUI_CFG = os.environ.get("NAPCAT_WEBUI_CFG", "")

    async def _port_open(self, port: int, timeout: float = 1.5) -> bool:
        try:
            fut = asyncio.open_connection("127.0.0.1", port)
            reader, writer = await asyncio.wait_for(fut, timeout=timeout)
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass
            return True
        except Exception:  # noqa: BLE001
            return False

    def _read_webui_token(self) -> str:
        try:
            import json as _json

            d = _json.load(open(self._WEBUI_CFG, encoding="utf-8"))
            return str(d.get("token") or "")
        except Exception:
            return ""

    def _pwd_md5(self) -> str:
        try:
            return open(self._PWD_MD5_FILE, encoding="utf-8").read().strip()
        except Exception:
            return ""

    @staticmethod
    def _post_json(url: str, body: dict, token: str = "", timeout: int = 60) -> dict:
        import json as _json
        import urllib.request

        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(
            url, data=_json.dumps(body).encode(), headers=headers, method="POST"
        )
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return _json.loads(r.read().decode())

    def _napcat_login_blocking(self, port: int = 6099) -> tuple[bool, str]:
        """调 NapCat WebUI 接口做账号密码登录。返回 (成功?, 说明)。"""
        import hashlib

        token = self._read_webui_token()
        md5 = self._pwd_md5()
        if not token:
            return False, "读不到 WebUI token"
        if not md5:
            return False, "读不到密码 md5（检查 NAPCAT_PWD_MD5_FILE 指向的文件）"
        base = f"http://127.0.0.1:{port}/api"
        try:
            h = hashlib.sha256((token + ".napcat").encode()).hexdigest()
            cred = self._post_json(f"{base}/auth/login", {"hash": h}).get("data", {}).get("Credential", "")
            if not cred:
                return False, "WebUI 凭证获取失败"
            st = self._post_json(f"{base}/QQLogin/CheckLoginStatus", {}, cred).get("data", {})
            if st.get("isLogin"):
                return True, "已处于登录状态"
            r = self._post_json(
                f"{base}/QQLogin/PasswordLogin",
                {"uin": self._AUTO_UIN, "passwordMd5": md5},
                cred,
            )
            if r.get("code") != 0:
                return False, f"密码登录失败：{r.get('message')}"
            data = r.get("data") or {}
            if data.get("needCaptcha"):
                return False, f"需要人工过验证码：{data.get('proofWaterUrl', '')}"
            return True, "密码登录成功"
        except Exception as exc:  # noqa: BLE001
            return False, f"调用异常：{exc}"

    async def _autologin_task(self):
        """AstrBot 启动后：若 OneBot 未连接，自动起 NapCat 并用账号密码登录。

        默认关闭（autologin_enable=false），避免和启动器/NapCat 面板抢着拉进程。
        """
        await asyncio.sleep(25)
        if not self._c("autologin_enable", False):
            logger.info("[自动登录] 未启用（autologin_enable=false），不拉进程")
            return
        try:
            if await self._ws_connected():
                logger.info("[自动登录] OneBot 已连接，跳过")
                return
            n = await self._napcat_count()
            if n == 0:
                logger.info("[自动登录] NapCat 未运行 → 拉起")
                self._start_napcat()
            else:
                logger.info(f"[自动登录] NapCat 已在运行（{n} 个实例），直接尝试登录")

            for _ in range(30):
                if await self._port_open(6099):
                    break
                await asyncio.sleep(2)
            else:
                logger.warning("[自动登录] WebUI 6099 未起来，放弃")
                return

            ok, msg = await asyncio.to_thread(self._napcat_login_blocking, 6099)
            if ok:
                logger.info(f"[自动登录] {msg}")
            else:
                logger.warning(f"[自动登录] 失败：{msg}")
                qr = self._export_qr()
                if qr:
                    logger.warning(f"[自动登录] 可扫码登录，二维码：{qr}")
            for _ in range(10):
                await asyncio.sleep(3)
                if await self._ws_connected():
                    logger.info("[自动登录] OneBot 已连接 ✅")
                    return
            logger.warning("[自动登录] 仍未连上 OneBot，等人工处理")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[自动登录] 异常：{exc}")

    # ---------------- 平台守护：NapCat 掉线自动重登 ----------------
    _NAPCAT_DIR = r"G:\bot相关\napcat"
    _NAPCAT_LOGDIR = r"G:\bot相关\logs"
    _ONEBOT_PORT = 6199

    async def _ws_connected(self) -> bool:
        """6199 上是否有 NapCat 连进来。"""
        try:
            proc = await asyncio.create_subprocess_exec(
                "powershell", "-NoProfile", "-Command",
                "(Get-NetTCPConnection -State Established -ErrorAction SilentlyContinue | "
                f"Where-Object {{ $_.LocalPort -eq {self._ONEBOT_PORT} -or $_.RemotePort -eq {self._ONEBOT_PORT} }} | "
                "Measure-Object).Count",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
            out, _ = await proc.communicate()
            return int((out or b"0").strip() or 0) > 0
        except Exception:
            return True  # 查询失败时不轻举妄动

    async def _napcat_count(self) -> int:
        """当前有几个 napcat 进程（多开会互踢，必须保持 1 个）。"""
        try:
            proc = await asyncio.create_subprocess_exec(
                "powershell", "-NoProfile", "-Command",
                "(Get-CimInstance Win32_Process -Filter \"Name='node.exe'\" | "
                "Where-Object { $_.CommandLine -like '*napcat*' } | Measure-Object).Count",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
            out, _ = await proc.communicate()
            return int((out or b"0").strip() or 0)
        except Exception:
            return -1

    async def _napcat_alive(self) -> bool:
        n = await self._napcat_count()
        return True if n < 0 else n > 0

    async def _kill_napcat(self) -> None:
        try:
            import subprocess
            ps = (
                "Get-CimInstance Win32_Process -Filter \"Name='node.exe'\" | "
                "Where-Object { $_.CommandLine -like '*napcat*' } | "
                "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
            )
            subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                           capture_output=True, timeout=25)
        except Exception:
            pass

    def _start_napcat(self, uin: str = "2") -> None:
        """用快速登录拉起 NapCat（免扫码）；ticket 失效时它会退化成出二维码。"""
        try:
            os.makedirs(self._NAPCAT_LOGDIR, exist_ok=True)
            log = os.path.join(self._NAPCAT_LOGDIR, "napcat.log")
            import subprocess
            # with 保证异常路径也会关闭父进程这边的句柄：
            # 子进程已继承 fd，Popen 返回后父进程关闭自己的副本不影响它。
            with open(log, "ab") as log_fh:
                subprocess.Popen(
                    [os.path.join(self._NAPCAT_DIR, "node.exe"), "index.js", "-q", uin],
                    cwd=self._NAPCAT_DIR,
                    stdout=log_fh,
                    stderr=subprocess.STDOUT,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            logger.info("[平台守护] 已尝试拉起 NapCat（-q 快速登录）")
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[平台守护] 拉起 NapCat 失败: {exc}")

    def _export_qr(self) -> str:
        """把二维码复制到固定位置，方便人扫。"""
        try:
            src = os.path.join(self._NAPCAT_DIR, "napcat", "cache", "qrcode.png")
            if not os.path.isfile(src):
                return ""
            if time.time() - os.path.getmtime(src) > 300:
                return ""  # 超过 5 分钟的旧码不提醒
            dst = os.path.join(self._NAPCAT_LOGDIR, "napcat_qr.png")
            shutil.copy2(src, dst)
            return dst
        except Exception:
            return ""

    async def _platform_guard_loop(self):
        """平台守护（默认只观察不自动重启，避免多实例互踢）。

        要在配置里打开 platform_guard_enable=true 才会自动拉起/重启 NapCat。
        """
        await asyncio.sleep(45)
        if not self._c("platform_guard_enable", False):
            logger.info("[平台守护] 只观察模式（不自动重启）；需要自动重登请在插件配置开启 platform_guard_enable")
            while True:
                try:
                    ok = await self._ws_connected()
                    if not ok:
                        n = await self._napcat_count()
                        logger.warning(f"[平台守护] OneBot 未连接，NapCat 实例数={n}（需人工处理）")
                except asyncio.CancelledError:
                    raise
                except Exception:
                    pass
                await asyncio.sleep(120)
        logger.info("[平台守护] 已启动（掉线自动重登）")
        fail_rounds = 0
        while True:
            try:
                ok = await self._ws_connected()
                if ok:
                    fail_rounds = 0
                else:
                    fail_rounds += 1
                    n = await self._napcat_count()
                    if n > 1:
                        logger.warning(f"[平台守护] 发现 {n} 个 NapCat 实例（会互踢）→ 清理后只留一个")
                        await self._kill_napcat()
                        await asyncio.sleep(4)
                        self._start_napcat()
                        await asyncio.sleep(25)
                    elif n == 0:
                        logger.warning("[平台守护] 检测到 OneBot 未连接且 NapCat 未运行 → 启动")
                        self._start_napcat()
                        await asyncio.sleep(25)
                    elif fail_rounds == 3:
                        # 进程活着但连不上（通常需要扫码）→ 只重启一次，避免反复互踢
                        logger.warning("[平台守护] OneBot 长时间未连接（进程在）→ 重启一次 NapCat")
                        # 只杀 napcat 相关进程，绝不 taskkill 全部 node.exe（会误杀 DSH 本体）
                        try:
                            import subprocess
                            ps = (
                                "$ids = Get-CimInstance Win32_Process -Filter \"Name='node.exe'\" | "
                                "Where-Object { $_.CommandLine -like '*bot\\u76f8\\u5173\\napcat*' } | "
                                "Select-Object -ExpandProperty ProcessId; "
                                "foreach ($i in $ids) { Stop-Process -Id $i -Force -ErrorAction SilentlyContinue }"
                            )
                            subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                                           capture_output=True, timeout=20)
                        except Exception:
                            pass
                        await asyncio.sleep(3)
                        self._start_napcat()
                        await asyncio.sleep(25)
                    qr = self._export_qr()
                    if qr:
                        logger.warning(
                            f"[平台守护] 需要扫码登录，二维码已导出：{qr}（扫完即可恢复）"
                        )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"[平台守护] 循环异常: {exc}")
            await asyncio.sleep(45)

    async def _proxy_guard_loop(self):
        """每 60 秒一次：直连不通→拉起代理；直连恢复→关掉自己拉起的代理。"""
        started_by_me = False
        direct_ok_streak = 0
        await asyncio.sleep(20)  # 等 AstrBot 启动完成
        logger.info("[代理守护] 已启动（随 AstrBot 运行）")
        while True:
            try:
                direct = await self._tcp_ok(self._GUARD_HOST, self._GUARD_PORT)
                if direct:
                    direct_ok_streak += 1
                    if started_by_me and direct_ok_streak >= 3 and await self._proxy_running():
                        if self._stop_clash():
                            started_by_me = False
                            logger.info("[代理守护] 直连已恢复，已关闭自己拉起的代理")
                else:
                    direct_ok_streak = 0
                    if not await self._proxy_running():
                        if self._start_clash():
                            started_by_me = True
                            logger.info("[代理守护] 直连不通 → 已拉起 Clash Party")
                            await asyncio.sleep(10)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"[代理守护] 循环异常: {exc}")
            await asyncio.sleep(60)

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
        """赛尔号话题：禁止联网搜索/凭记忆，必须走本地库工具。"""
        if req is None or not self._c("strict_source", True):
            return
        msg = (getattr(event, "message_str", "") or "")[:300]
        try:
            chat_facts = self.kb.facts_for_chat(msg, 5)
        except Exception:
            chat_facts = []
        # ★ 2026-11-17：原来「只要召回任意规则就算赛尔话题」，而召回线只有 2 分，
        #   结果「上下文占用还严重吗」这种闲聊也被注入了精灵机制规则（bot 的抱怨）。
        #   现在：本身不像赛尔话题时，要求**强证据**（6 分）才注入。
        _seer_like = self._looks_seer(msg) or self._focus_active(event)
        if not _seer_like:
            try:
                _strong = self.kb.facts_for_chat(msg, 5, min_score=6)
            except Exception:  # noqa: BLE001
                _strong = []
            if not _strong:
                logger.info(f"[赛尔注入] 跳过（非赛尔话题，规则分数不足）msg={msg[:30]!r} "
                            f"弱命中={len(chat_facts)} 条")
                return
            chat_facts = _strong
        logger.info(
            f"[赛尔注入] 进入 msg={msg[:36]!r} seer={self._looks_seer(msg)} "
            f"focus={self._focus_active(event)} facts={len(chat_facts)}"
        )
        try:
            from astrbot.core.agent.message import TextPart
            parts = getattr(req, "extra_user_content_parts", None)
            if parts is None:
                logger.warning("[赛尔注入] extra_user_content_parts 为 None，注入失败")
                return
            pool_kw = [w for w in ("限二", "限三", "限零", "限2", "限3", "禁用池", "池子", "专家池", "点池") if w in msg]
            if pool_kw:
                pools = self.kb.pool_list()
                brief = "｜".join(f"{p['label']} {len(p['pets'])} 只" for p in pools)
                _pver = ""
                try:
                    _pver = self.kb.pool_data_version()
                except Exception:
                    _pver = ""
                _vline = f"（数据版本 {_pver}）" if _pver else ""
                pieces = [
                    f"【本条涉及巅峰池·概览】{brief}{_vline}",
                    "要具体名单就调 seer_pool(pool=…)；数据来自手册 pvp.db。"
                    "★ 档期/版本只能引用上面这个时间，库里没写的日期不许自己补；"
                    "pvp.db 的 ban_* 档期字段本来就是空的，说「未标注」即可。",
                ]
                for w in pool_kw:
                    hit = self.kb.pool_match(w)
                    if hit:
                        pieces.append(f"{hit['label']}名单（{len(hit['pets'])} 只）：" + "、".join(hit["pets"]))
                parts.append(TextPart(text="\n".join(pieces)))
            # 克制问句自动计算：「A打B几倍」直接算好塞进来。
            # 目的：模型对双属性克制极易凭记忆答错（最典型：自然/圣灵打电 答成 ×2，
            # 实际是双2特例 ×4）。工具虽然存在（seer_type_chart），但模型经常不调。
            try:
                _tq = self.kb.type_query_answer(msg)
            except Exception:
                _tq = ""
            if _tq:
                parts.append(TextPart(text=_tq))
                logger.info(f"[赛尔注入] 克制自动计算已注入 msg={msg[:30]!r}")
            # 特性默认值：玩家说「精神/强袭/坚硬」但没给星级时，按满配默认值算，
            # 免得模型自己瞎猜一个百分比。
            try:
                _trait_hits = [w for w in ("精神", "强袭", "坚硬") if w in msg]
            except Exception:
                _trait_hits = []
            if _trait_hits:
                _lines = ["【本条涉及特性·玩家没给星级时按下表默认值，别自己猜】"]
                if "精神" in _trait_hits:
                    _lines.append("· **精神**（特殊攻击伤害增加）：默认按**满星 8%** 计（星0~5 = 3/4/5/6/7/8%）。"
                                  "只对**特殊攻击**生效。")
                if "强袭" in _trait_hits:
                    _lines.append("· **强袭**（物理攻击伤害增加）：默认按**满星 8%** 计（星0~5 = 3/4/5/6/7/8%）。"
                                  "只对**物理攻击**生效。")
                if "坚硬" in _trait_hits:
                    _lines.append("· **坚硬**（受到任何伤害减少）：默认按 **10%** 计。"
                                  "**有 bug：星3 就封顶 10%，星4 反而更低、星5 也是 10%**；"
                                  "库内文案写的 12%/14% **不可采信**。")
                _lines.append(
                    "口径：**精神/强袭是「额外增伤」乘区**（作用在连击总伤之后、与通用增伤相乘，"
                    "不是相加进通用那一档）；**坚硬是「额外减伤」**，"
                    "与晨曦这类通用减伤**连乘**：总减伤 = 1−(1−通用)×(1−额外)。"
                    "例：晨曦10%(通用)+坚硬10%(额外) = 19%，不是 20%。"
                )
                parts.append(TextPart(text="\n".join(_lines)))
                logger.info(f"[赛尔注入] 特性默认值已注入 {_trait_hits} msg={msg[:26]!r}")
            # 「强能」是宝石、「强袭」是特性——只差一个字，模型极易混用。
            # 两者乘区也不同（通用 vs 额外），混了会算出完全不同的数。
            try:
                _q_name = "强能" in msg
                _x_name = "强袭" in msg or "精神" in msg
                _is_qn = _q_name or _x_name
            except Exception:
                _is_qn = False
            if _is_qn:
                _l = ["【先分清名字·「强能」和「强袭」不是一个东西】"]
                if _q_name:
                    _l.append("· **强能＝宝石**：自身处于能力提升状态时，攻击伤害 +5/10/15/20/25%（Ⅰ~Ⅴ，满级 **25%**）。"
                              "属**通用增伤**——与晨曦、爆伤等**相加**进同一乘区。需**真实**强化才触发（虚拟等级不算）。")
                if "强袭" in msg:
                    _l.append("· **强袭＝特性**：物理攻击伤害 +3/4/5/6/7/8%（星0~5，满星 **8%**）。"
                              "属**额外增伤**——与通用增伤**相乘**（独立乘区），且**只对物理攻击**生效。")
                if "精神" in msg:
                    _l.append("· **精神＝特性**：特殊攻击伤害 +3~8%，同样是**额外增伤**，只对**特殊攻击**生效。")
                _l.append("→ 口诀：**强能进通用（相加），强袭/精神进额外（相乘）**；一个管“伤害提升”，一个管“物理/特殊”限定。")
                parts.append(TextPart(text="\n".join(_l)))
                logger.info(f"[赛尔注入] 强能/强袭辨析已注入 msg={msg[:26]!r}")
            # 冰王（外号 48）「强化接先手」= 连击技：听到这个组合就按连击口径提示，
            # 免得模型把先手当成一次普通攻击（它有 90 次、翻倍后 180 次）。
            try:
                # 技能名本身就是唯一标识：凝寒止喧/傲视千川只有冰王有
                _cold = any(w in msg for w in ("冰王", "48", "冰魄", "柯尔德",
                                               "凝寒止喧", "傲视千川", "傲视"))
                _first = any(w in msg for w in ("先手", "凝寒止喧", "傲视", "强化接"))
                _is_cold_open = _cold and _first
            except Exception:
                _is_cold_open = False
            if _is_cold_open:
                parts.append(TextPart(text=(
                    "【冰王（外号 48）的「强化接先手」是连击技·必须按连击公式】\n"
                    "先手＝**凝寒止喧 #37809**：威力 **1**、物理、冰系、先制+3，"
                    "**连续攻击 90 次**，**自身处于真实能力提升状态时效果翻倍 → 180 次**。\n"
                    "强化＝**傲视千川 #26781**：全属性 **+1**（对手冰封时翻倍→+2）、"
                    "下 2 回合攻击伤害 **额外 +100%**（独立乘区 ×2）、下 2 回合全技能先制+2。\n"
                    "所以「傲视接先手」= 攻击先按等级换算（如 700×1.5=1050）→ 进 base（威力用 **1**）"
                    "→ ×本系1.5 → ×克制 → ×浮动 → ×**180 连击** → ×通用增伤（强能等）→ ×傲视 **×2**。\n"
                    "四处最易错：① 威力当 90 算（90 是**次数**不是威力）② 连击漏翻倍（用 90）"
                    "③ 攻击不按等级换算（用 700 而非 1050，少约 33%）"
                    "④ 傲视 100% 当通用增伤（它是**额外增伤独立乘区**，与强能**相乘**不是相加）。"
                )))
                logger.info(f"[赛尔注入] 冰王强化接先手（连击）已注入 msg={msg[:26]!r}")
            # 「视为 / 虚拟等级」自动注入：这类判定极易想当然。
            # 典型错法：看到「视为能力提升」就以为能吃强能宝石「处于能力提升状态」——
            # 实际虚拟等级不参与「处于…」判定（库里「虚拟等级的作用边界」条早有结论）。
            try:
                _is_xuni = any(w in msg for w in
                               ("视为", "当作", "算作", "视弱为强", "视强为弱",
                                "虚拟", "处于能力提升", "处于强化", "无视强化"))
            except Exception:
                _is_xuni = False
            if _is_xuni:
                parts.append(TextPart(text=(
                    "【本条涉及「视为/虚拟等级」·边界规则，别想当然】\n"
                    "虚拟能力等级（逆命之威、弥沦之镜、攻击时视弱为强 等）**只改数值计算**，"
                    "**不改状态判定、不改按级数结算**。\n"
                    "· 反例1（吃不到）：古龙逆命之威、冰王凝寒止喧的「视为强化」"
                    "**都不满足**强能宝石「自身处于能力提升状态」的判定 → 吃不到那 25%。\n"
                    "· 反例2（拿不走）：虚拟强化**也不会**被对手的消强 / 无视强化吃掉。\n"
                    "· 反例3（不按级算）：衔烛「每有1级能力下降吸45」只认**真实**弱化级数。\n"
                    "判据：写「视为/当作」≠ 真的处于该状态；要触发「处于…」类增益，必须是真的实际等级。"
                )))
                logger.info(f"[赛尔注入] 虚拟等级边界已注入 msg={msg[:30]!r}")
            # 连击问句自动注入：遇到「连击 / 几连 / X连击 / 连段」时，
            # 强行把新版公式与取整规则摆给模型，并禁止「威力×次数」这种错法。
            # 目的：模型口算连击几乎必错（实测会把威力×次数当单次高威力，低威力场景能差 60%）。
            try:
                _is_combo = any(w in msg for w in
                                ("连击", "几连", "连段", "二连", "三连", "四连", "五连",
                                 "2连", "3连", "4连", "5连", "多段", "连打"))
            except Exception:
                _is_combo = False
            if _is_combo:
                parts.append(TextPart(text=(
                    "【本条涉及连击·必须按新版连击公式，禁止口算近似】\n"
                    "公式：[(等级×0.4+2)×**面板威力**×攻击÷防御÷50+2]×本系×克制×浮动(217~255)/255"
                    "×暴击抗性×暴击系数×**连击次数**\n"
                    "取整：全部向下取整；方括号是整体不可拆；**浮动算完要取整，之后每步都 floor**。\n"
                    "三条硬纪律：\n"
                    "① **绝不能把「威力×次数」当一次高威力技能**——base 里的 +2 只加一次，"
                    "这样会系统性偏低（威力1×90段差 −60%，威力90×4段差 −1.5%）。\n"
                    "② **浮动只掷一次**，连击次数是最后乘的系数，不是每段各算各的再相加。\n"
                    "③ 玩家给了攻击/防御就**必须调 seer_damage(hit_count=N, attack_type=…, defend_type=…)** 实算，"
                    "不要自己凑数；没给参数就显式写「按 攻击X/防御Y 假设」。\n"
                    "连击次数口径：一般是「1 + 精灵先制等级」，上限看技能描述；"
                    "**别把先制数当连击数**（先制3 → 4 连）。"
                )))
                logger.info(f"[赛尔注入] 连击纪律已注入 msg={msg[:30]!r}")
            # 术语自动识别：用户话里出现官方词条名 → 自动附官方定义。
            # 目的：防止模型对「最优系别 / 未触发 / 之后 / 时点」这类词凭印象发挥。
            # 数据来自手册 glossary_entry（595 条），跳过单字与「待补」占位。
            try:
                _terms = self.kb.glossary_terms_in(msg, max_n=5)
            except Exception:
                _terms = []
            if _terms:
                _lines = ["【本条涉及的官方词条定义·一律以此为准，别凭印象解释】"]
                for _t in _terms:
                    _lines.append(
                        f"- {_t['name']}（{_t['kind_label'][:30]}）：{_t['desc'][:200]}"
                    )
                _lines.append(
                    "规则：① 上述定义与你记忆冲突时，**以词条为准**；"
                    "② 标了「专属名词·归一化描述」的（kind1）是**概要**，"
                    "判某只精灵的实际效果时**必须再去 seer_soulmark 读魂印原文**，"
                    "词条可能放大主体范围（例：宁界之律词条写「己方在场精灵」，"
                    "实际 <5 层只作用自身）；"
                    "③ 若玩家问的词条这里没出现，先调 seer_glossary 查一次再回答，"
                    "**不要说「库里没有」**——表名是 glossary_entry，别查成 glossary。"
                )
                parts.append(TextPart(text="\n".join(_lines)))
                logger.info(
                    f"[赛尔注入] 术语命中 {len(_terms)} 条："
                    + "｜".join(f"{x['name']}(k{x['kind']})" for x in _terms)
                )
            # 玩家之前教过的规则：按原话关键词 + 别名（表哥/表姐…）召回，跨群/私聊通用
            if chat_facts:
                pieces = [
                    "【玩家已确认的规则·本条相关（优先于你记忆与原文推断）】"
                ]
                # 注入预算制：facts 实测最长 1447 字、中位仅 120 字，
                # 所以按「总预算 + 单条上限」给，绝大多数条目可以完整注入。
                # 旧写法 `700 if idx < 2 else 260` 会把第 3 条起砍到 260 字，
                # 关键数值（如「对手最大体力50%」）常被拦腰截断，模型只能靠猜——
                # 实测出现过「追加【大招威力一半】的百分比伤害」这种编造。
                # 预算 8000：实测 6 条召回最坏合计约 6668 字，8000 可保证 0 截断；
                # 若用 6000 则有半数问题会把第 6 条砍到只剩百余字。
                _BUDGET = 8000
                _SINGLE_MAX = 1500
                used = 0
                truncated = False
                for idx, (t, c) in enumerate(chat_facts):
                    room = _BUDGET - used
                    if room <= 120:
                        truncated = True
                        break
                    cap = min(len(c), _SINGLE_MAX, room)
                    if len(c) > cap:
                        truncated = True
                        pieces.append(
                            f"- {t}：{c[:cap]}…【本条已截断】"
                        )
                    else:
                        pieces.append(f"- {t}：{c}")
                    used += cap
                if truncated:
                    pieces.append(
                        "注意：上面有规则被标了【本条已截断】或未完全展开。"
                        "**被截断的条目必须调 seer_recall 读全文再答，不准凭残句推测数值**；"
                        "尤其「百分比伤害」「最大体力X%」「消耗/吸取」「斩杀线」这类数字，"
                        "截断后极易被误读成别的意思。"
                    )
                pieces.append(
                    "用法：玩家说的「表哥/表姐/表亲」等代称，按上面规则直接答；"
                    "「表哥」=帝皇之钺(#3404)、「表姐」=帝皇之御(#3512)，这两个俗称已入 pet_alias，"
                    "可以正常去 seer_pet 查；要查帝皇之戎团体系另用 帝皇之戎(#4950)。"
                    "俗称查不到时按规则里点出的精灵名再查一次，不要说「库里翻不到」。"
                )
                pieces.append(
                    "【务必遵守·别把算例当前提】上面规则里的具体数字（血量、攻击、防御、"
                    "「受到 1000 固伤」「H=1200」等）绝大多数是**某组假设下的算例**，不是通用前提。"
                    "玩家没给这些参数时：①不要默认套用那组数字往下算；"
                    "②优先给公式与口径（如 实扣=量−floor(量×抗性)、月亮按实际恢复量、连击=单段×次数）；"
                    "③确实要给数就显式写出「按 X/Y/Z 假设」。"
                    "反过来，玩家给了具体数值就**用玩家的**，不要拿规则里的示例值覆盖。"
                )
                pieces.append(
                    "【别整段复述】以上是规则原文，留给你核对与算数用，**不要照抄进回复**。"
                    "群聊里按你自己的说话风格，压缩成一两句结论＋关键原因就够；"
                    "只有玩家明确要细节（「展开说」「给我算一遍」）时才铺开。"
                )
                rendered = "\n".join(pieces)
                parts.append(TextPart(text=rendered))
                # ★ 2026-11-09（用户反馈「还是需要提醒一下才反应过来」）：
                #   光把「整词不要拆」写进 seer_mintmark 的 docstring 不够 ——
                #   实测 bot 收到「火王冠名」还是拆成「火焰」「王」「火之狂野」去查，
                #   「火焰」会命中「火焰喷射刻印」，是**完全不同的印**，越查越偏。
                #   所以消息里只要出现「冠名」就直接把对照表塞进去，别让它猜。
                if "冠名" in msg:
                    parts.append(TextPart(text=(
                        "【刻印·冠名类别名】「XX冠名」是**完整的一个刻印别名**，"
                        "不是「XX」+「冠名」两个词，**别拆**。对照表：\n"
                        "  火王冠名=焚世之炎　水王冠名=沧海之笙　冰王冠名=寂杀之凌\n"
                        "  飞王冠名=拥风之羽　混飞冠名=黯辰之羽　草王冠名=繁馨之芳\n"
                        "  混地冠名=无间之岳　魂地冠名=悼亡之岳　邪灵王冠名=冥妖之寂\n"
                        "  秘战冠名=源生之契　古龙冠名=龙荒之息　暗冰冠名=寒渊之月\n"
                        "  火电冠名=灼雷之迅　圣逼冠名=圣耀之霆　暴逼冠名=轰天之霆\n"
                        "  普王冠名=不败之冕　次王冠名=源星之埃　混暗冠名=永噤之夜\n"
                        "查的时候 keyword 传整词（如 keyword=\"火王冠名\"）。"
                        "拆词会查到别的刻印——比如「火焰」会命中「火焰喷射刻印」，"
                        "那是完全不同的东西。整词查不到再说查不到，别自己造词重试。"
                    )))
                logger.info(
                    f"[赛尔注入] 已注入 {len(chat_facts)} 条规则（{used} 字"
                    f"{'，有截断' if truncated else '，全部完整'}）"
                    f" 示例标注={'有' if '【示例·非默认前提】' in rendered else '无'}"
                    f" 召回={'｜'.join(t[:16] for t, _ in chat_facts[:3])}"
                )
            # 原话里出现精灵名 → 自动附一张精简卡片，避免模型不查就编
            try:
                found = self.kb.pets_in_text(msg, 2)
            except Exception:
                found = []
            if found:
                cards = []
                for pid, pname in found:
                    try:
                        cards.append(f"- {pname}（#{pid}）：{self.kb.pet_card(pid)}")
                    except Exception:
                        continue
                if cards:
                    parts.append(TextPart(text=(
                        "【本条提到的精灵·本地库卡片】\n" + "\n".join(cards) +
                        "\n说明：以上是库里的原始字段，只准在此基础上回答；"
                        "库里没写的机制、倍率、概率、判定顺序一律不要补充或推测。"
                        "要更细的技能/魂印原文再调 seer_skill / seer_soulmark。"
                    )))
            hits = self.kb.term_hits(msg, 4)
            if hits:
                piece = "\n".join(f"- {h['name']}：{h['desc']}（{h['src']}）" for h in hits)
                parts.append(TextPart(text="【本条提到的基础概念·直接用这个定义】\n" + piece))
            # 问到「精灵王」→ 用第五技能「不微弱」判据直接核定，别让模型凭名字猜
            if found and any(k in msg for k in ("精灵王", "是不是王", "什么王", "王者", "王吗")):
                try:
                    _king_lines = []
                    for _pid, _pname in found[:2]:
                        _ks = self.kb.king_status(_pid)
                        if _ks.get("is_king"):
                            _why = "；".join(_ks.get("why") or []) or "第五带不微弱"
                            _king_lines.append(
                                f"- {_pname}（#{_pid}）是精灵王"
                                + (f"，身份={_ks['role']}" if _ks.get("role") else "")
                                + f"。依据：{_why}"
                            )
                        else:
                            _king_lines.append(
                                f"- {_pname}（#{_pid}）不是精灵王"
                                + ("（名册里也没有）" if not _ks.get("known") else "")
                                + "。依据：第五不带「伤害不会出现微弱」"
                            )
                    if _king_lines:
                        parts.append(TextPart(text=(
                            "【精灵王核定·按第五技能判据，直接采用】\n" + "\n".join(_king_lines)
                        )))
                except Exception:
                    pass

            parts.append(TextPart(text=(
                "【数据源纪律·赛尔号】本条涉及赛尔号，事实必须来自本地 SeerAPI 库："
                "先调 seer_pet / seer_skill / seer_moveset / seer_soulmark / seer_effect / seer_term 等工具。"
                "严禁调用联网搜索工具（如 grok_web_search），严禁凭训练记忆编造数值。"
                "属性克制倍率、伤害数值一律以 seer_type_chart / seer_damage 的返回为准，"
                "禁止自己在脑内做倍率合成（含免疫、双双克制这些特殊分支极易算错）。"
                "【算伤害·先套抗性】默认对手三项抗性点满 35%（暴击伤害 / 固定伤害 / 百分比伤害），"
                "调用 seer_damage 时不传抗性参数即按满抗性计算；"
                "抗性口径：实扣 = floor(伤害量×抗性)，余数保留（1 点粉伤过 35% 仍打出 1 点）；"
                "多段固伤/粉伤必须用 flat_segments / percent_segments 逐段传参、逐段过抗再相加，"
                "禁止先合计再乘一次抗性。回答里要先写明「按对手满抗性」这个前提。"
                "只有玩家明确说对手没点抗性时，才把三项抗性传 0 并在回答中说明。"
                "【体力前提】算百分比/固伤类伤害时，对手体力必须用玩家给的实际值（H）；"
                "玩家没给也没说「按1100算」时，先问一句对手多少血，"
                "禁止把之前例子里用过的1100体、238、137、163套到别的对手身上；换体力就重算 floor(H/3)、floor(H/8)。"
                "【通道清单】算伤害先把四条通道过一遍：红伤 / 固伤 / 粉伤 / 真伤，再加一条「每回合持续」（吸血、每回合固伤、异常伤害）按回合数累加；多回合连招要逐回合列，别只报红伤。"
                "【增减伤】增伤与减伤不许相减抵扣：先分别按通用/额外乘区算，总减伤 = 1-(1-通用)×(1-额外)，最后伤害 = 基础 × 增伤乘区 × (1-总减伤)；晨曦这类减伤归减伤侧，别当负增伤扣在增伤上。"
                "【进化形态优先】玩家只给基础名（尤纳斯/索伦森/谱尼这类）时，"
                "默认讲种族值最高的那个形态（原始黑洞·尤纳斯 / 混沌魔君索伦森 / 圣灵谱尼），"
                "不要拿最初版本当答案；确实要聊老版本时再说明区别。"
                "【通用名词先查词条】问「吸血/减伤/护盾/致命一击/烧伤」这类通用效果名，"
                "先调 seer_glossary 拿手册词条与语法模板；专属效果用 seer_effect。"
                "【术语/判定先搜规则库】遇到「未触发」「触发」「回合数」「取整」这类判定词，"
                "先调 seer_rules(keyword=那个词) 看玩家确认过的定义，再回答；"
                "不要在没搜的情况下说「库里没给定义」。"
                "工具返回「未收录」时，直接说明未收录并向玩家确认，不要改用搜索或猜测。"
                "【不熟悉的精灵·只表态不展开】遇到库里资料不全、或你本身没把握的精灵（例如希拓、星礼这类），"
                "不要自由发挥、不要编机制与数值、不要拼凑看似合理的判定顺序；"
                "有人问起就简单说一句自己的看法（定位/强不强/常见玩法印象），"
                "并说明「具体数据我没细看/库里不全」，把细节留给玩家补充。"
                "宁可少说，也不要为了显得懂而胡说——乱说会让群友反感。"
                "给配招建议时默认按「先手 / 强化 / 免控 / 150大招 / 第五技能」五格排，先查 seer_moveset 对号；空元这类有既定流派的按流派摆位走。"
            )))

            # ── 条件注入（2026-11-06 从固定底座下沉）─────────────────────
            # 原先把这几条塞在底座里，每轮都发，实测占底座 71%。
            # 下沉后底座从 2193 字降到 ~1360 字，简单问句一条都不命中。
            # 判断用完整 message_str：msg 被截到 300 字，长消息会漏判。
            _full = getattr(event, "message_str", "") or ""

            # ★ 2026-11-25 鱼片：**判据看群友怎么说**，不靠工具里硬拦。
            #   说了「生成 / 算一张 / 画 / 按刻印算」→ 他要的是现算，走 seer_config_card；
            #   只是问「XX 怎么配 / 有没有配置图」→ 优先发群友投稿（seer_player_config）。
            _cfgw = ("配置", "配装", "怎么配", "配置图", "面板图", "抄作业", "怎么搭")
            _genw = ("生成", "算一张", "算一下", "帮我算", "画一张", "画个", "按刻印")
            if any(k in _full for k in _cfgw):
                if any(k in _full for k in _genw):
                    parts.append(TextPart(text=(
                        "【配置：他要你算】群友话里有「生成/算/画/按刻印」这类字眼 → 他要的是"
                        "**你现算的数值图**，直接调 seer_config_card 生成；不用先发群友投稿截图。"
                    )))
                else:
                    parts.append(TextPart(text=(
                        "【配置：先看投稿】群友只是问「怎么配 / 有没有配置图 / 抄作业」→ "
                        "**先调 seer_player_config**。它回「有 N 套投稿」时，**必须把清单转述给群友、"
                        "等他说「看第 N 套」再发图；这一次回答里不要自己再算一张**"
                        "（2026-11-25 实测：问「奥斯卡配置」时它直接按最新形态算了一张，"
                        "等群友提醒才去查投稿 —— 别抢答）。只有它回「没有投稿」时才自己算。"
                        "（投稿是别人的实拍截图，config_card 是你按刻印算的，别混着说。）"
                    )))

            if any(k in _full for k in ("血色", "战之狂热", "战刀", "炸盾", "碎盾", "英卡洛斯")):
                parts.append(TextPart(text=(
                    "【战刀盾量】玩家说「血色和战之狂热都点了」时，护盾一律按 700 算（血色400 + 战之狂热6种强化×50=300），"
                    "炸盾 = 700吃盾 + 400碎盾 = 1100 固伤（过抗后按段算），并且必须额外计入碎盾效果（400固伤 + 流血80/回合）；"
                    "只有玩家只说点了血色时才按 400 盾、800 固伤。不许已点两层仍按400算，也不许漏碎盾。"
                )))

            if "晨曦" in _full:
                parts.append(TextPart(text=(
                    "【晨曦分档】算红伤时若对手是晨曦套：先看粉伤有没有把对手压到半血以下——"
                    "粉伤在红伤之前结算，压过半线则晨曦减伤由10%翻为20%，保底红按20%扣，否则只按10%。"
                    "这20%是从「粉伤先结算→对手过线→减伤翻倍」推出来的结果，不是玩家给定或默认套用的常数："
                    "禁止说成『按你说的20%减伤』『按默认20%算』，必须把因果链讲出来。"
                )))

            if "空元" in _full or "告命" in _full:
                parts.append(TextPart(text=(
                    "【空元】先确认「告命」有没有失力宝石；失力流派摆位＝二号叵告命（绑失力宝石）/ 三号乂免控 / 四号卌阅世 / 一号仐150 / 五号卪第五，"
                    "免控＝敕界归元、先手＝阅世、150／大招＝神忏福音之章、强化＝告命诗途。"
                "代指（150/130/85、免控/先手/强化/大招/吸血）要按该精灵技能表对号，别跨精灵套；无失力传统摆位只作参考。"
                    "失力宝石本身只挂一回合减伤、几乎无用，关键是 0 级弱化也能挂回合效果来触发告命锁切，所以一级就够。"
                )))

            if any(k in _full for k in ("战绩", "段位", "星数", "胜率", "胜场", "阵容", "出战", "待命", "米米号")):
                parts.append(TextPart(text=(
                    "【游戏内实时查询·两个工具绝不合并】问巅峰战绩/段位/胜率/打了几场 → 只调 seer_pvp；"
                    "问阵容/出战/待命/带了哪几只 → 只调 seer_roster。"
                    "两件事要分开问就分开答，禁止一次把两个工具都调、也禁止把战绩和阵容拼在同一条回复里。"
                    "群里没人 @我 时不要调这两个工具，只回「要查这个请 @我」。"
                )))
        except Exception as exc:  # noqa: BLE001
            # ★ 2026-11-04：原来是 logger.debug，导致 term_hits 缺失这种
            #   「整段注入静默失效」藏了很久没人发现（L789 抛异常后，
            #   基础概念、精灵王判定、以及整段数据源纪律全部被跳过）。
            #   改为 warning，下次再缺会直接在日志里看到。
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
        """查询赛尔号精灵资料：属性、种族值、魂印、主要技能、图鉴简介。

        默认只列技能名 + 威力/PP。**要更多就传 detail** —— 省得再逐个调别的工具：
        · detail="skills"   附带每个技能的属性和效果（原来是逐个 seer_skill，5 个技能 5 次）
        · detail="moveset"  附带配招参考（原来要再调一次 seer_moveset）
        · detail="all"      上面两样都要

        Args:
            name(string): 精灵名，支持简称与模糊匹配，如「环源」「北鸟」
            detail(string): 留空=只列技能名；"skills"=加技能详情；
                "moveset"=加配招参考；"all"=两样都加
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
        pets = self.kb.find_pets(name)
        if not pets:
            return f"未收录精灵「{name}」。"
        pid, pname = pets[0]
        fixed = self.kb.get_moveset(pid)
        if fixed:
            detail = self.kb.get_moveset_detail(pid) or self._build_moveset_detail(pname, fixed, pid)
            return detail + (
                "\n（玩家已定型：这里只确定「带哪几个技能」，"
                "**不代表摆放位次** —— 位次按玩法定（空元尤其如此，失力流/免控流摆法不同），"
                "别自己排；要调整先问玩家）")
        g = self.kb.pet_skills_grouped(pid)

        def tag(x):
            """技能标签：先制/属性/威力/效果条数 —— 不加标记 LLM 看不出哪条是先手、哪条是白板"""
            bits = []
            if x.get("priority"):
                bits.append(f"先制{x['priority']:+d}")
            if not x.get("power"):
                bits.append("属性")
            if x.get("power"):
                bits.append(f"威{x['power']}")
            # ★ 效果条数（2026-11-06 玩家规则）：
            #   旧技能效果少于 3 条的基本不用看，标出来让 LLM 直接跳过，
            #   不用逐条读描述再判断。
            n_eff = len(x.get("effects") or [])
            bits.append(f"{n_eff}条" if n_eff else "白板")
            return x["name"] + (f"({'·'.join(bits)})" if bits else "")

        # ═══════════════════════════════════════════════════════════
        # 配招模板规则（2026-11-06）
        # 常规 5 格：先手 / 强化 / 免控(弹控) / 大招 / 第五
        # 觉醒精灵的规律：新第五 + 新先手 + 新属性 + 新大招，替换 4 个，
        # 旧技能只留 1 个可选。所以判断「该留哪个旧技能」= 看觉醒四件套
        # 缺哪一格，再从旧技能里补。
        # ═══════════════════════════════════════════════════════════
        FUNC_PAT = {
            "免控": [r"免疫(?:并反弹)?(?:所有)?(?:受到的)?异常", r"免疫所有异常", r"免疫异常"],
            "弹控": [r"(?:免疫并)?反弹(?:所有)?(?:受到的)?异常"],
            # ★ 2026-11-06 玩家澄清：「次免」只算**无条件**的那种
            #   （混元天尊「虚空桎梏」/ 弑序神罗「命轮无常」：属性词条直接写
            #    「免疫下2次自身受到的异常状态」），
            #   **有条件触发的不算免控词条**：
            #     「消除成功则己方免疫下1次受到的异常状态」← 要消成功
            #     「未触发则免疫下1次受到的攻击伤害」       ← 要前一条没中
            #     「反转成功则己方免疫下1次受到的异常状态」 ← 要反转成功
            #   所以「次免」不放进正则表，改用 funcs() 里的条件判断（见下）。
            "弱免": [r"免疫(?:能力下降|受到的?弱化|所有能力下降)"],
            "强化": [r"全属性\+(?:1|2)", r"全属性提升",
                     # ★ 2026-11-08 补：游戏有两种写法，原来只认第一种
                     #   简写「全属性+1」
                     #   完整「技能使用成功时，100%改变自身特攻等级+2」← 中间有「等级」
                     #   漏了完整写法 → 拂晓兔「永不分离」（改特攻+2/防御+1/特防+1）
                     #   被当成没有强化，推荐五格判「强化=缺」。
                     r"(?:攻击|防御|特攻|特防|速度|命中)(?:等级)?\+(?:1|2)"],
            "吸血": [r"吸取对手(?:最大)?体力", r"吸取对手最大体力的"],
            "回血": [r"恢复自身(?:最大)?体力", r"恢复自身全部体力"],
            "控制": [r"(?:令|使)对手[^，。；]{0,8}(?:睡眠|麻痹|害怕|疲惫|石化|冰冻|"
                     r"烧伤|中毒|混乱|寄生|诅咒|空定)"],
        }

        # 无条件次免的判定：找「免疫下N次」，看它前面 12 个字里有没有条件词。
        # ★ 2026-11-06 玩家规则 —— 只有无条件的算免控：
        #     混元天尊「虚空桎梏」：免疫下2次自身受到的异常状态   → 算
        #     弑序神罗「命轮无常」：免疫下2次自身受到的异常状态   → 算
        #     瀚宇星皇「瀚空之门」：…；己方免疫下2次受到的异常状态；… → 算（前面是分号）
        #   有条件的**不算**：
        #     消除成功则…免疫下1次 / 未触发则…免疫下1次 / 反转成功则…免疫下1次
        _COND_WORDS = ("则", "若", "成功", "失败", "未触发", "低于", "高于", "消耗", "命中后")

        def _has_uncond_cimian(e: str) -> bool:
            import re as _re
            # ★ 2026-11-08 修：必须后面跟「异常」才算免控。
            #   原来只匹配「免疫下N次」，把「免疫下1次对手的攻击」也算进去了 ——
            #   那是免**伤害**，不是免**异常**。
            #   实例：灵巢「无念归空净」〔固有〕技能无效时免疫下1次对手的攻击
            #        → 被误判成「次免」，导致它被当成免控技。
            for m in _re.finditer(r"免疫下?\d?次[^，。；]{0,8}异常", e):
                prefix = e[max(0, m.start() - 12):m.start()]
                if not any(w in prefix for w in _COND_WORDS):
                    return True
            return False

        def funcs(x):
            """给一条技能打功能标签

            ★ 2026-11-08 修「强化」假阳性：
              「令对手全属性+1」是**给对手强化**（负面效果），不是自己的强化。
              实例：灵巢「无念归空净」〔固有〕…免疫成功则令对手全属性+1
                    → 被误判成「强化」，跟真正的强化技「魂殒若梦」抢位置。
            """
            import re as _re
            hit = set()
            for e in (x.get("effects") or []):
                for name, pats in FUNC_PAT.items():
                    if name == "强化":
                        # ★ 必须用 pats（FUNC_PAT["强化"]），不能硬编码正则 ——
                        #   2026-11-08 就在这里踩过：FUNC_PAT 补了「…等级+2」的完整写法，
                        #   这里还是老的 `全属性\+(?:1|2)|全属性提升`，
                        #   结果拂晓兔「永不分离」仍然判成没强化。
                        for _p in pats:
                            if _re.search(_p, e):
                                head = e[max(0, e.find("+") - 12):e.find("+")]
                                if "对手" in head:
                                    continue      # 给对手的，不算
                                hit.add("强化")
                                break
                        continue
                    if any(_re.search(p, e) for p in pats):
                        hit.add(name)
                # 无条件次免单独判（不能用纯正则，要看上下文条件词 + 必须是「异常」）
                if _has_uncond_cimian(e):
                    hit.add("次免")
            return hit

        # 觉醒核心（第五 + Lv0 + 进阶）覆盖了什么
        core = []
        core += g.get("fifth_new") or []
        core += g.get("lv0") or []
        core += g.get("new_skills") or []
        covered = set()
        slots = set()
        # ★ 2026-11-06 玩家定：**不要用威力判大招**，按词条数排。
        #   理由（实测）：
        #   · 爱夏拉：移形换影 威140 但只 1 条效果（辅助），魅影清歌 威130 有 2 条，
        #     净灵咒 威90 先制+3 有 4 条——按威力会把辅助当大招。
        #   · 爱夏拉的「先手」有两个（净灵咒 4条 / 灵剑封魂 2条），都是先制+3，
        #     只能靠词条数分主次。
        #   · 有 0 威力属性技、低威力先手、高威力但白板技能混在一起，威力完全不可靠。
        #
        # ★ 攻击/属性 用 category_id 区分（1=物理 2=特殊 4=属性），
        #   不能用 power>0 —— 变威力技能威力显示为 0 但仍是攻击技能。
        def is_atk(x):
            return (x.get("category_id") or 0) in (1, 2)

        core_atk = [x for x in core if is_atk(x) and not x.get("fifth")]
        core_all_uniq = {x["id"]: x for x in core}
        for x in core_all_uniq.values():
            if x.get("fifth"):
                slots.add("第五")
            if "强化" in funcs(x):
                slots.add("强化")
            if "免控" in funcs(x) or "弹控" in funcs(x) or "次免" in funcs(x):
                slots.add("免控/弹控")
        # 先手：先制>=3 的攻击技能（可能多条，只要有一条就算占位）
        if any((x.get("priority") or 0) >= 3 for x in core_atk):
            slots.add("先手")
        # 大招：攻击技能里 age 排除先手(priority>=3) 之后，词条数最多的那条
        #   ★ +1/+2 先制的也算大招候选（玩家 2026-11-06 明确）
        big_atk = [x for x in core_atk if (x.get("priority") or 0) < 3]
        if big_atk:
            best = max(big_atk, key=lambda x: (len(x.get("effects") or []), x.get("power") or 0))
            if len(best.get("effects") or []) >= 3:
                slots.add("大招")
        missing = [s for s in ("先手", "强化", "免控/弹控", "大招", "第五") if s not in slots]
        # ★ 只有「有觉醒」的精灵才出五格模板（2026-11-06）
        #   模板的语义是「觉醒四件套覆盖了哪几格，缺哪格从旧技能补」。
        #   没觉醒的精灵（lv0 / new_skills 都空）不存在这个前提，
        #   硬套会把 legacy 里的先手/强化全判成缺失，反而误导。
        #
        # ★ 2026-11-08 修（配招规则.md 边界③）：原来只看「lv0/new_skills 非空」，
        #   但核心只有 2 个的精灵（战之狂热·英卡洛斯 = 第五 + 虐饕伏苍斩）也会触发，
        #   于是被判「❌先手 ❌强化 ❌免控」，实际它靠旧技能和魂印 —— 纯误报。
        #   改成：觉醒核心（第五+lv0+进阶新增，去重）**≥3 个**才出模板。
        _core_n = len(core_all_uniq)
        has_awaken = _core_n >= 3

        # ★ 一格多用（配招规则.md 边界②）
        #   沧岚「水月幽溟」= 全属性+1（强化）+ 免疫并反弹异常（免控/弹控），
        #   一个技能顶两格。不标出来会以为五格是 5 个技能填的，实际只用 4 个。
        _multi_skill = []
        for x in core_all_uniq.values():
            _f = funcs(x)
            _n = 0
            if "强化" in _f:
                _n += 1
            if ("免控" in _f or "弹控" in _f or "次免" in _f):
                _n += 1
            if _n >= 2:
                _multi_skill.append(x["name"])

        lines = [f"【{pname}】配招参考"]
        _remain_slots = 5          # 五格之外还剩几个技能位（无觉醒时按 5 算）
        if has_awaken:
            lines.append(
                "【五格模板】" + "  ".join(
                    ("✅" + s) if s not in missing else ("❌" + s)
                    for s in ("先手", "强化", "免控/弹控", "大招", "第五")
                )
            )
            if missing:
                note = ""
                if "大招" in missing:
                    note = "（该精灵没有 140+ 的非第五攻击技能时，第五兼大招位，不用硬补）"
                lines.append(f"【缺口】{'、'.join(missing)} → 优先从旧技能里补这几项{note}")
            else:
                lines.append("【缺口】无，五格已满，旧技能只按手感微调")
            # ★ 一格多用提示（边界②）
            if _multi_skill:
                lines.append(
                    f"⚠ {'、'.join(_multi_skill)} 一个技能同时顶多格 —— "
                    f"别当成两个技能；五格看着满，实际技能位还有富余")
            # ★ 剩余技能位建议：五格覆盖不到的功能（回血/吸血/控制/弱免）
            #   判定依据：先看 core 已经占了哪些 FUNC_PAT 标签，没被占的才推荐。
            #   实例：沧岚五格里「回血/护盾」没人管 → 第 5 格带沧海永存（补控/续航/护盾）。
            _covered = set()
            for x in core_all_uniq.values():
                _covered |= funcs(x)
            _gap_funcs = [f for f in ("回血", "吸血", "控制", "弱免") if f not in _covered]
            if _gap_funcs:
                _own_sk = [x for v in g.values() for x in v if (x.get("owners") or 1) == 1]
                _sugg = []
                for fn in _gap_funcs:
                    _h = [x for x in _own_sk
                          if fn in funcs(x) and not x.get("fifth")
                          and x["id"] not in core_all_uniq]
                    _h.sort(key=lambda x: -len(x.get("effects") or []))
                    if _h:
                        _sugg.append(f"{fn}→{_h[0]['name']}({len(_h[0].get('effects') or [])}条)")
                if _sugg:
                    lines.append("【剩余技能位建议】按没被覆盖的功能挑（独占·词条多的优先）："
                                 + "；".join(_sugg))

            # ★ 推荐五格（2026-11-08）：直接把「该带哪几条」列出来。
            #   群友问「该带哪五个」时，✅/❌ 不如名字直接。
            #   缺口处理：大招缺但第五威力 >=140 → 标「第五兼」，不算真缺。
            _own_pool = [x for v in g.values() for x in v if (x.get("owners") or 1) == 1]
            _pools = (list(core_all_uniq.values()), _own_pool)
            _is_atk2 = lambda x: (x.get("category_id") or 0) in (1, 2)

            def _first(pred):
                for pool in _pools:
                    c = sorted([x for x in pool if pred(x)],
                               key=lambda x: -len(x.get("effects") or []))
                    if c:
                        return c[0]
                return None

            _chosen = {}
            if g.get("fifth_new"):
                _chosen["第五"] = g["fifth_new"][0]
            _sp2 = _first(lambda x: (x.get("priority") or 0) >= 3 and _is_atk2(x))
            if _sp2:
                _chosen["先手"] = _sp2
            _big2 = _first(lambda x: _is_atk2(x) and not x.get("fifth")
                           and (x.get("priority") or 0) < 3
                           and len(x.get("effects") or []) >= 3)
            if _big2:
                _chosen["大招"] = _big2
            _qh2 = (_first(lambda x: "强化" in funcs(x) and (x.get("category_id") or 0) == 4)
                    or _first(lambda x: "强化" in funcs(x)))
            if _qh2:
                _chosen["强化"] = _qh2
            _mk2 = (_first(lambda x: bool({"免控", "弹控", "次免"} & funcs(x))
                           and (x.get("category_id") or 0) == 4)
                    or _first(lambda x: bool({"免控", "弹控", "次免"} & funcs(x))))
            if _mk2:
                _chosen["免控"] = _mk2

            _fifth_pw = (g["fifth_new"][0].get("power") or 0) if g.get("fifth_new") else 0
            _parts = []
            for _s in ("先手", "强化", "免控", "大招", "第五"):
                _x = _chosen.get(_s)
                if _x:
                    _parts.append(f"{_s}={_x['name']}")
                elif _s == "大招" and _fifth_pw >= 140:
                    _parts.append("大招=第五兼（威%d）" % _fifth_pw)
                else:
                    _parts.append(f"{_s}=缺")
            _in_use = len({id(x) for x in _chosen.values()})
            _remain_slots = max(0, 5 - _in_use)
            lines.append("【推荐五格】" + " / ".join(_parts))
            _miss_real = [s for s in ("先手", "强化", "免控") if s not in _chosen]
            if _miss_real:
                # ★ 真缺时直接给候选（2026-11-08）：只提示「缺」没用，要能挑
                _gap_pick = []
                for _s2 in _miss_real:
                    if _s2 == "强化":
                        _pred2 = lambda x: "强化" in funcs(x)
                    elif _s2 == "免控":
                        _pred2 = lambda x: bool({"免控", "弹控", "次免"} & funcs(x))
                    else:
                        _pred2 = lambda x: (x.get("priority") or 0) >= 3 and _is_atk2(x)
                    _c2 = [x for x in _own_pool
                           if _pred2(x) and (x.get("category_id") or 0) == 4]
                    if not _c2:
                        _c2 = [x for x in _own_pool if _pred2(x) and not x.get("fifth")]
                    _c2.sort(key=lambda x: -len(x.get("effects") or []))
                    if _c2:
                        _gap_pick.append(
                            f"{_s2}→{_c2[0]['name']}({len(_c2[0].get('effects') or [])}条)")
                lines.append(
                    f"（真缺：{'、'.join(_miss_real)}"
                    + (f" —— 候选：{'；'.join(_gap_pick)}" if _gap_pick else " —— 库里没有可补的")
                    + f"；已用 {_in_use} 个技能位）")
            else:
                lines.append(f"（已用 {_in_use} 个技能位，游戏共 5 格"
                             + (f"，剩 {5-_in_use} 位按上面建议补）" if _in_use < 5 else "）"))

            # ★ 第五转化（2026-11-08，阴灵魂姬踩出来的）
            #   手册 pets.ExtraMoves 里的第五才是真正带的；ShowExtraMoves 是转化产物。
            #   这类精灵的第五**带哪条都一样**，战斗时按专属效果变成指定的那条，
            #   所以不能只说「第五=XXX」，必须把转化链摊开。
            _conv = []
            try:
                import re as _re_conv
                for _e in (self.kb.pet_effects(pid) or []):
                    _txt = (_e.get("desc") or "")
                    _m = _re_conv.search(r"第五技能转化为([^；;。|]+)", _txt)
                    if _m:
                        _conv.append((_e.get("name") or "", _m.group(1).strip()))
            except Exception:
                _conv = []
            if _conv:
                lines.append("【第五转化】这只的第五战斗中会变，带哪条都一样：")
                for _cn, _ct in _conv:
                    lines.append(f"  · 获得「{_cn}」→ 第五转化为 {_ct}")

        # ── 代称对照（2026-11-08 新增）─────────────────────────────
        # 群友常按「150 / 先手 / 强化 / 免控」叫技能。让 LLM 从 20+ 条里自己扫容易漏，
        # 这里直接给出**这只精灵**的映射。
        #
        # ★ 候选池必须和下面 legacy 处理**同一口径**，否则会把不该看的也列出来：
        #   ① 排除系列共用技能（owners > 1）—— 圣光灵神SP 那批前置老技能就是共用的
        #   ② Lv0 / 觉醒新增 / 第五 优先（core）
        #   ③ 词条数降序（一般来说条数越多越实在，但有特例）
        #   ④ 同一功能 core 已有，就不再列旧技能（新旧重复带新的）
        _all_own = [x for v in g.values() for x in v if (x.get("owners") or 1) == 1]
        _all_shared = [x for v in g.values() for x in v if (x.get("owners") or 1) > 1]
        _core = ((g.get("fifth_new") or []) + (g.get("lv0") or [])
                 + (g.get("new_skills") or []))
        _leg_hi = [x for x in _all_own
                   if len(x.get("effects") or []) >= 3 and not x.get("priority")
                   and x["id"] not in {y["id"] for y in _core}]

        def _pick(pred, limit=3):
            """三级兜底：core → 独占旧技能 → 系列共用。

            ★ 2026-11-08：不能只认 owners==1。
              圣光灵神SP 有独占的强化/免控（驱魇逐邪/圣堂之护），应该用它们，
              别去列前置老形态那批共用技能；
              但天启星魂的「万象星罗/残星稀落」本身就是共用技能（owners>1），
              一刀切会把它的强化/免控判成「无」。
              所以：**独占里有就用独占，独占没有才退到共用**。
            """
            for pool in (_core, _leg_hi, _all_shared):
                hits = sorted([x for x in pool if pred(x)],
                              key=lambda x: -len(x.get("effects") or []))
                if hits:
                    return hits[:limit]
            return []

        _alias_lines = []
        # 威力代称：独占技能里找，按词条数降序（大招通常是词条最多的那条）
        _p150 = sorted([x for x in _all_own if (x.get("power") or 0) == 150],
                       key=lambda x: -len(x.get("effects") or []))
        if _p150:
            _alias_lines.append("  150 → " + " / ".join(
                f"{x['name']}({len(x.get('effects') or [])}条)" for x in _p150[:3]))
        # 先手：全量独占里找先制 ≥3（不经过 effects 过滤，先制本身就是硬指标）
        _sp3 = sorted([x for x in _all_own if (x.get("priority") or 0) >= 3],
                      key=lambda x: (-(x.get("priority") or 0), -(x.get("power") or 0)))
        if _sp3:
            _alias_lines.append("  先手 → " + " / ".join(
                f"{x['name']}(先制{x['priority']:+d})" for x in _sp3[:3]))
        _qh = _pick(lambda x: "强化" in funcs(x) and (x.get("category_id") or 0) == 4)
        if not _qh:      # 属性技里没有，才退回任意技能的强化效果
            _qh = _pick(lambda x: "强化" in funcs(x))
        _alias_lines.append(
            "  强化 → " + (" / ".join(x["name"] for x in _qh)
                          if _qh else "（技能里没有；看魂印或旧技能）"))
        _mk = _pick(lambda x: ("免控" in funcs(x) or "弹控" in funcs(x)
                               or "次免" in funcs(x))
                    and (x.get("category_id") or 0) == 4)
        if not _mk:
            _mk = _pick(lambda x: ("免控" in funcs(x) or "弹控" in funcs(x)
                                   or "次免" in funcs(x)))
        _alias_lines.append(
            "  免控 → " + (" / ".join(x["name"] for x in _mk)
                          if _mk else "（技能里没有，但**魂印可能有**，别直接说这只没免控）"))
        # ★ 2026-11-08：一格多用检测（配招规则.md 边界②）
        #   实例：沧岚「水月幽溟」= 全属性+1（强化）+ 免疫并反弹异常（免控/弹控）。
        #   不标出来的话 bot 会当成两个技能，以为五格满了，实际只用掉 1 格。
        _dual = {x["name"] for x in _qh} & {x["name"] for x in _mk}
        if _dual:
            _alias_lines.append(
                f"  ⚠ {'、'.join(sorted(_dual))} 一个技能同时顶「强化+免控」两格 —— "
                f"别当成两个技能，五格模板看着满了，实际还会空出一格")
        if _alias_lines:
            lines.append("【代称对照】（按这只精灵对号；已排除系列共用与白板技能）")
            lines.extend(_alias_lines)

        if g.get("lv0"):
            lines.append(
                "★ Lv0·道具开启（不用练级，优先看这组——觉醒给的新技能基本都在这里）："
                + "、".join(tag(x) for x in g["lv0"])
            )
            # ★ 2026-11-08：Lv0 是「可选补位」，不是「都要带」。
            #   实例：拂晓兔给了 4 个 Lv0（心灵转换/制约/净化/相通），
            #   但五格已经用 4 个技能填满，只剩 1 位 —— 是 4 选 1，不是全带。
            #   「新技能优先」的正确含义是：**同一功能**有新旧两条时带新的，
            #   不是「新技能都塞进去」。
            if len(g["lv0"]) > 1:
                _lv0_hint = (
                    f"  ↳ 这 {len(g['lv0'])} 个是**可选补位**，不必全带"
                )
                if _remain_slots > 0:
                    _lv0_hint += f"（五格之外还剩 {_remain_slots} 位 → {len(g['lv0'])} 选 {_remain_slots}）"
                else:
                    _lv0_hint += "（五格已占满，这组是备选/替换用）"
                _lv0_hint += "。「新技能优先」= 同一功能新旧二选一带新的，不是全塞"
                lines.append(_lv0_hint)
        sp = sorted(
            [x for v in g.values() for x in v if x.get("priority")],
            key=lambda x: (-x["priority"], -(x.get("power") or 0)),
        )
        if sp:
            lines.append("★ 先制技能（按先制度排序，先手优先看这里）：" + "、".join(tag(x) for x in sp))
        if g["fifth_new"]:
            f = g["fifth_new"][0]
            lines.append(f"第五（一般带这条）：{tag(f)}")
        if g["fifth_old"]:
            names = "、".join(tag(f) for f in g["fifth_old"])
            lines.append(f"旧第五（可替换，但通常不用）：{names}")
        if g["new_skills"]:
            lines.append("本次新增技能：" + "、".join(tag(x) for x in g["new_skills"]))
        if g["legacy"]:
            # ★ 2026-11-06 玩家规则：
            #   ① 只看**独占技能**（owners == 1）。骁勇战魂/斗气护体这类
            #      英卡洛斯系列共用的技能（3 只都有）不算候补，会误导配招。
            #   ② 效果少于 3 条的基本不用看，直接不列
            #   ③ 有先制的旧技能已经在上面的「★ 先制技能」行里出现过，不重复列
            #   觉醒技能不套②——「王·天冕奉世」只有 1 条效果但仍是必带。
            legacy_all = g["legacy"]
            legacy_shared = [x for x in legacy_all if (x.get("owners") or 1) > 1]
            legacy_hi = [
                x for x in legacy_all
                if (x.get("owners") or 1) == 1
                and len(x.get("effects") or []) >= 3
                and not x.get("priority")
            ]
            if legacy_hi:
                # ★ 排序规则（2026-11-06 玩家定）：词条数优先，满足模板次之
                #   ① 效果条数降序 —— 条数多说明功能实在，是最硬指标
                #   ② 同等条数时，能补五格缺口的排前面
                #   ③ 再同等看威力
                def fills_score(x):
                    f = funcs(x)
                    s = 0
                    if "免控/弹控" in missing and ("免控" in f or "弹控" in f):
                        s += 1
                    if "强化" in missing and "强化" in f:
                        s += 1
                    return s

                def fills(x):
                    f = funcs(x)
                    got = []
                    if "免控" in missing and "免控" in f:
                        got.append("免控")
                    if "免控/弹控" in missing and ("免控" in f or "弹控" in f):
                        got.append("免控/弹控")
                    if "强化" in missing and "强化" in f:
                        got.append("强化")
                    return got

                legacy_hi.sort(
                    key=lambda x: (
                        -len(x.get("effects") or []),
                        -fills_score(x) if has_awaken else 0,
                        -(x.get("power") or 0),
                    )
                )
                parts = []
                for x in legacy_hi[:8]:
                    fi = fills(x)
                    parts.append(tag(x) + (f"→补{'+'.join(fi)}" if fi and has_awaken else ""))
                lines.append("其余可选（独占·按词条数排序；带「→补」的是能填缺口的）：" + "、".join(parts))
            if legacy_shared:
                shared_names = "、".join(x["name"] for x in legacy_shared[:10])
                lines.append(f"（已排除 {len(legacy_shared)} 个系列共用技能，如 {shared_names}）")
        lines.append("提醒：第五只能带一个；新技能优先；威力不是唯一标准，控制/续航/先制按场合配。")
        lines.append("★ 跟觉醒新技能效果类型重复的旧技能不要带（强化/免控/弹控/吸血这类同一功能只留一个）。")
        lines.append("要看某条技能的完整效果，用 seer_skill 查它（很多技能 info 字段为空，效果在 effects 里）。")
        return "\n".join(lines)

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
        """查询刻印（全能刻印/专属刻印）的完整数值，含隐藏(额外)数值。

        Args:
            keyword(string): 刻印名或关键字。
                ★ **整词传进来，不要拆**。下面几种都是**完整的一个名字**：
                  · 完整刻印名：九曲之刃 / 焚世之炎 / 圣战之渊α
                  · 系列+方向：九天攻 / 圣战体 / 卡布达体（会按系列挑该项最高的）
                  · 单只外号：梅花 / 毛毛 / 青龙
                  · **冠名类**：火王冠名 / 水王冠名 / 暴逼冠名 / 圣逼冠名 / 普王冠名
                    —— 「XX冠名」是一个整体，**别拆成「火焰」「王」「火之狂野」去查**，
                    直接 `keyword="火王冠名"` 就能查到「焚世之炎」。
                    这类名字库里存的就是全称，拆了反而查不到。
            pet(string): 可选。给精灵名时**按这只精灵的流派**选物攻/特攻版
                （空元行者是特攻向 → 圣战之鸿α；伏尔格安是物攻向 → 圣战之渊α）。
                不给就两个版本都列出来，别只报物攻版。

        提示：
          · 查不到时**别自己拆词重试**，先把整词原样传一次；
            整词不行再考虑查 seer_glossary 看是不是术语。
          · 只问"XX是什么刻印/多少属性"用本工具；
            问"某精灵该装哪三个"用 seer_mint。
        """
        kw = str(keyword or "").strip()
        if not kw:
            return "请给出刻印名，例如「圣战无限」。"

        # ★ 2026-11-08：给了精灵名就先按这只精灵的流派分流，
        #   否则「圣战体」这种成对系列永远返回物攻版（bot 实测：
        #   空元行者和伏尔格安都出圣战之渊α，特攻精灵直接白给）。
        _pet_style = ""
        _pet_name = str(pet or "").strip()
        if _pet_name:
            try:
                _hits = self.kb.find_pets(_pet_name, limit=1)
                if _hits:
                    _st = self.kb.pet_stats(_hits[0][0]) or {}
                    _pet_style = self.kb.pick_style_by_stats(_hits[0][1])
                    _pet_name = _hits[0][1]
            except Exception:
                _pet_style = ""

        # ①-b ★ 2026-11-17：先判「这是不是系列名」。
        #   bot 报过：查「赤洲龙子」只出 5 条，实际有 9 个名字（18 条含两版本），
        #   漏了赑屃/狴犴/负屃/螭吻 —— 因为下面那句 limit 硬编码 5。
        #   群友说「一龙子」时想知道**这个系列有哪几种**，少列等于砍掉一半选择，
        #   所以系列走单独分支：全列，按名字去重，每条只给一行摘要。
        _series_rows = []
        try:
            _series_rows = self.kb.mint_series(kw)
        except Exception:  # noqa: BLE001
            _series_rows = []
        if len({r.get("name") for r in _series_rows}) >= 4:      # ≥4 个不同名字才算「系列」
            _seen = {}
            for r in _series_rows:
                _nm = str(r.get("name") or "")
                if _nm and _nm not in _seen:
                    _seen[_nm] = r
            lines = [f"【刻印·{kw}（系列 {len(_seen)} 种）】"]
            for _nm, r in sorted(_seen.items()):
                _v = r.get("vals") or {}
                _txt = "，".join(
                    f"{cn}{int(_v.get(k) or 0)}"
                    for k, cn in (("atk", "攻"), ("def", "防"), ("sp_atk", "特攻"),
                                  ("sp_def", "特防"), ("spd", "速"), ("hp", "体"))
                    if int(_v.get(k) or 0)
                )
                _tot = sum(int(x or 0) for x in _v.values())
                lines.append(f"- {_nm}：{_txt or '无数值'}｜{_tot}")
            # ★ 2026-11-18：bot 报过「单行格式只剩一版，玩家想找物攻/特攻的另一版
            #   会不知道还存在」。成对的刻印（一个 atk 有值、一个 sp_atk 有值、
            #   数值还一样）就是同一系列的物攻版/特攻版，末尾统一说一句，
            #   比每条都带尾巴省字（9 条 × 12 字 vs 一句话）。
            _pairs = []
            _by_vals = {}
            for _nm2, _r2 in _seen.items():
                _v2 = _r2.get("vals") or {}
                _key = (int(_v2.get("def") or 0), int(_v2.get("sp_def") or 0),
                        int(_v2.get("spd") or 0), int(_v2.get("hp") or 0))
                _by_vals.setdefault(_key, []).append(
                    (_nm2, int(_v2.get("atk") or 0), int(_v2.get("sp_atk") or 0)))
            for _k2, _grp in _by_vals.items():
                if len(_grp) != 2:
                    continue
                (_n1, _a1, _s1), (_n2, _a2, _s2) = _grp
                if _a1 and _s2 and not _s1 and not _a2:
                    _pairs.append((_n1, _n2))
                elif _a2 and _s1 and not _s1 is None and not _a1:
                    _pairs.append((_n2, _n1))
            if _pairs:
                _ptxt = "、".join(f"{a}（物攻）↔ {b}（特攻）" for a, b in _pairs)
                lines.append("")
                lines.append(f"※ 成对的是同一系列的物攻版/特攻版，按精灵流派选：{_ptxt}")
            return "\n".join(lines)

        # ① 手册优先：MintMark 含 BaseAttriValue / MaxAttriValue / ExtraAttriValue
        manual = []
        try:
            manual = self.kb.mintmark_manual_search(kw, 5, style=_pet_style)
        except Exception:
            manual = []
        if manual:
            lines = [f"【刻印·{kw}（手册）】"]
            for r in manual:
                name = r["name"]
                tag = ""
                if "α" in name or "β" in name:
                    tag = "（进阶/升级版，α 打不出来就说「进阶版」或用 a 代替）"
                if r.get("hide"):
                    tag += "（隐藏刻印）"
                # ★ 2026-11-09（P7）：标出几角 —— 玩家说「五角/二角」就是按这个分的。
                #   非全能刻印没有几角，但要说清是什么类型：
                #   有几个名字里带「全能」的其实是老版能力刻印（高级全能刻印 /
                #   全国巅峰联赛专属全能刻印 / 王者级均衡刻印…），不说会误会。
                _cn = r.get("corner")
                if _cn:
                    tag += f"（{_cn}角）"
                elif r.get("kind"):
                    tag += f"（{r['kind']}）"
                lines.append(f"- {name}{tag}")
                # ★ 2026-11-09：技能刻印六项全 0，真正的信息在效果上。
                #   不显示这行的话，查「撞击刻印」只能看到「合计 0」，等于没查。
                if r.get("effect") and not _cn:
                    lines.append(f"    效果：{r['effect']}")
                lines.append(f"    满级：{self.kb._fmt_attrs(r['max'], 0)}")
                extra_txt = self.kb._fmt_attrs(r["extra"], 0)
                if extra_txt != "（无）":
                    lines.append(f"    隐藏额外：{extra_txt}")
                lines.append(
                    f"    合计：可见满级 {r['total']} → 含隐藏 {r['total_with_extra']}"
                )
                # ★ 2026-11-08：给了精灵名就按流派分流（上面已处理），
                #   没给就把**两版都列出来并各带数值** —— 光提示"另一版叫什么"
                #   不够，bot 实测还是会照抄物攻版（「特攻精灵直接白给」）。
                try:
                    pair = self.kb.mint_paired_version(name)
                except Exception:
                    pair = ""
                if pair:
                    _v = r["max"]
                    _kind = ("物攻版" if (_v[0] > 0 and _v[2] == 0)
                             else ("特攻版" if (_v[2] > 0 and _v[0] == 0) else ""))
                    if _pet_style:
                        lines.append(
                            f"    （已按「{_pet_name}」的流派选了这版；要另一版直说）")
                    else:
                        _pv = self.kb.mint_vals(pair) or {}
                        _pvals = _pv.get("vals") or {}
                        if _pvals:
                            def _ord(idx):
                                return ["atk", "def", "sp_atk", "sp_def", "spd", "hp"][idx]
                            _ptxt = "，".join(
                                f"{self.kb._STAT_CN.get(k, k)}{int(_pvals.get(k) or 0)}"
                                for k in ("atk", "def", "sp_atk", "sp_def", "spd", "hp")
                                if int(_pvals.get(k) or 0))
                            lines.append(
                                f"    ★ 另一版（{pair}）：{_ptxt}｜合计 {sum(int(x or 0) for x in _pvals.values())}")
                        lines.append(
                            f"    ⚠ 上面这条是{_kind}。**特攻精灵用另一版，物攻精灵用这条** ——"
                            f"不确定就把精灵名带上重问（pet=精灵名）")
            lines.append(
                "（本地库已有隐藏数值，直接以此为准；已按含隐藏合计数排序，不要再联网查）"
            )
            return "\n".join(lines)

        # ② SeerAPI 兜底（只有 desc，不含隐藏值）
        _miss = self._db_missing()
        if _miss:
            return _miss
        rows = self.kb.mintmark_search(kw, 5)
        if not rows:
            return (
                f"刻印库里没有匹配「{kw}」的记录。"
                "换个写法（去掉「之/专属/全能」，或用「进阶版」代替 α）再试，不要联网搜索。"
            )
        lines = [f"【刻印·{kw}（本库 desc，未含隐藏值）】"]
        for r in rows:
            total = r.get("total") or 0
            name = str(r["name"])
            tag = "（进阶/升级版）" if ("α" in name or "β" in name) else ""
            lines.append(f"- {name}：{r['desc']}｜可见合计 {total}{tag}")
        lines.append("（此条来自 SeerAPI，缺额外/隐藏数值；如需完整数值可再问一次换个写法）")
        return "\n".join(lines)


    @llm_tool(name="seer_equip")
    async def seer_equip(self, event: AstrMessageEvent, target: str) -> str:
        """查【套装 / 称号 / 目镜】的具体加成数值 —— 三类一起试，命中哪个报哪个。

        # 什么时候用
        群友问「圣芒加多少」「晨曦之星战甲什么效果」「星光之旅加什么」「AH 目镜几攻」
        时用它。**算配装前想知道某件装备值不值得带**也用它。
        只问名字/效果文案用 seer_suit；**问六项具体加多少用这个**。

        # 注意
        三类的加成来源不同但都会给六项：套装读 suit_bonus_attr、
        称号读 title_attr_bonus、目镜读 equip_bonus_attr。
        套装另外带一段战斗效果原文（「背包内所有精灵速度、体力+60…」），也一并给出。

        Args:
            target(string): 套装名 / 称号名 / 目镜名，**简称就行**
                （「圣芒」「晨曦」「裁决」「神话」「星光之旅」「漫游者-AH」「AH」）
        """  # noqa: D301
        t = str(target or "").strip()
        if not t:
            return "给个名字：套装 / 称号 / 目镜都行（「圣芒」「神话」「漫游者-AH」）"
        _cn = getattr(self.kb, "_STAT_CN", {}) or {}
        tried = []
        for kind, fn in (("套装", self.kb.lookup_suit),
                         ("称号", self.kb.lookup_title),
                         ("目镜", self.kb.lookup_eyepiece)):
            try:
                info = fn(t) or {}
            except Exception as exc:  # noqa: BLE001
                tried.append(f"{kind}查询出错：{type(exc).__name__}")
                continue
            if not info:
                continue
            vals = {k: int(v or 0) for k, v in (info.get("vals") or {}).items()}
            total = int(info.get("total") or sum(vals.values()))
            lines = [f"【{kind}】{info.get('name')}　六项和 {total}"]
            parts = [f"{_cn.get(k, k)}+{v}" for k, v in vals.items() if v]
            if parts:
                lines.append("  " + "  ".join(parts))
            else:
                lines.append("  （没有逐项面板加成）")
            text = str(info.get("text") or info.get("desc") or "").strip()
            if text:
                lines.append("  原文：" + (text[:260] + ("…" if len(text) > 260 else "")))
            return chr(10).join(lines)
        hint = "；".join(tried) if tried else ""
        return (f"套装 / 称号 / 目镜里都没找到「{t}」。"
                + (f"（{hint}）" if hint else "")
                + "　试试简称：圣芒 / 晨曦 / 裁决 / 神话 / 星光之旅 / 漫游者-AH")


    # 允许 seer_read_code 读取的根目录名（就是 3 个赛尔插件）
    _CODE_ROOTS = ("astrbot_plugin_seer_expert", "astrbot_plugin_seer_info",
                   "astrbot_plugin_seer_dsh")
    _CODE_EXTS = (".py", ".j2", ".html", ".json", ".md", ".txt", ".css", ".js")

    def _resolve_code_path(self, rel: str) -> tuple[str | None, str]:
        """把用户给的相对路径解析成一个**白名单内**的真实文件路径。

        返回 (绝对路径, 错误说明)；路径非法或越界时返回 (None, 原因)。
        """
        import os as _os

        raw = str(rel or "").strip().replace("\\", "/").lstrip("/")
        if not raw:
            return None, "给个路径，比如 db.py 或 service.py"
        if ".." in raw.split("/"):
            return None, "路径里不能有 .."
        if _os.path.isabs(raw) or (len(raw) > 1 and raw[1] == ":"):
            return None, "只收相对路径（如 db.py），不收绝对路径"
        if not raw.lower().endswith(self._CODE_EXTS):
            return None, "只能读源码/模板/文档：" + " ".join(self._CODE_EXTS)

        base = _os.path.dirname(_os.path.abspath(__file__))
        plugins_root = _os.path.dirname(base)          # ...\plugins
        cur_name = _os.path.basename(base)             # 当前插件名

        # 支持两种写法：只写文件名（默认本插件） / 写全 插件名/文件
        cands = []
        if raw.split("/")[0] in self._CODE_ROOTS:
            cands.append(_os.path.join(plugins_root, raw))
        else:
            cands.append(_os.path.join(base, raw))

        for cand in cands:
            real = _os.path.realpath(cand)
            # ★ 关键：realpath 之后再校验，防符号链接跳出白名单
            ok = any(
                _os.path.commonpath([real, _os.path.realpath(_os.path.join(plugins_root, r))])
                == _os.path.realpath(_os.path.join(plugins_root, r))
                for r in self._CODE_ROOTS
                if _os.path.isdir(_os.path.join(plugins_root, r))
            )
            if not ok:
                continue
            if _os.path.isfile(real):
                return real, ""
        return None, f"没找到「{raw}」（只在 {cur_name} 和另外两个赛尔插件里找）"


    @llm_tool(name="seer_equip_compare")
    async def seer_equip_compare(self, event: AstrMessageEvent,
                                 suits: str = "", titles: str = "",
                                 eyes: str = "") -> str:
        """把**多件**套装 / 称号 / 目镜摆成一张表横向对比，六项对齐、标出每列最高。

        # 什么时候用
        群友问「圣芒和裁决哪个好」「星光之旅和神话差多少」「这几个目镜怎么选」时用它。
        **单件查数值用 seer_equip，两件以上对比用这个** —— 别来回切。

        # 输出长这样
        ```
        【套装】
          名称           六项和   攻击  防御  特攻  特防  速度  体力
          圣芒佑界套装      500     80    80    80    80    80   100  ← 最高
          影翼裁决套装      460     60    60    60    60    90   130
        ```

        # 注意
        · 三类可以同时给，也可以只给一类
        · 每类按六项和降序排，最上面那个就是这类的性价比之王
        · 某类只给一件也会正常输出（虽然没什么可比性）

        Args:
            suits(string): 套装名，逗号分隔，如 `圣芒,裁决`
            titles(string): 称号名，逗号分隔，如 `星光之旅,神话`
            eyes(string): 目镜名，逗号分隔，如 `漫游者-AH,漫游者-AS`
        """
        import unicodedata

        def _dw(x: str) -> int:
            """显示宽度：中文/全角算 2。f-string 的 <N 只数字符，中文会错开。"""
            return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in x)

        def _lpad(x: str, w: int) -> str:
            return x + " " * max(0, w - _dw(x))

        def _rpad(x: str, w: int) -> str:
            return " " * max(0, w - _dw(x)) + x

        _cn = getattr(self.kb, "_STAT_CN", {}) or {}
        keys = ["atk", "def", "sp_atk", "sp_def", "spd", "hp"]
        _NAME_W = 16
        head = ("  " + _lpad("名称", _NAME_W) + _rpad("六项和", 7)
                + "".join(_rpad(_cn.get(k, k), 5) for k in keys))

        def _split(v: str) -> list[str]:
            return [x.strip() for x in str(v or "").replace("，", ",").split(",") if x.strip()]

        def _table(group: list[str], label: str, fn) -> list[str]:
            rows = []
            for name in group:
                try:
                    info = fn(name) or {}
                except Exception:  # noqa: BLE001
                    info = {}
                if not info:
                    rows.append((None, name, {}))
                    continue
                vals = {k: int((info.get("vals") or {}).get(k, 0) or 0) for k in keys}
                rows.append((info.get("name") or name,
                             int(info.get("total") or sum(vals.values())), vals))
            # 按六项和降序（查不到的沉底）
            rows.sort(key=lambda r: (r[1] is not None, r[1] or 0), reverse=True)
            # 每列最高 —— **0 不参与比较**（影翼裁决只有三项有值，
            # 拿它去跟「防御 0」比会得出「它防御最高」的荒唐结论）
            best = {}
            for k in keys:
                vals_k = [r[2].get(k, 0) for r in rows if r[1] is not None and r[2].get(k, 0) > 0]
                best[k] = max(vals_k) if vals_k else 0
            best_total = max((r[1] for r in rows if r[1] is not None), default=0)

            out = [f"【{label}】", head]
            for nm, tot, vl in rows:
                if tot is None:
                    out.append("  " + _lpad(nm, _NAME_W) + _rpad("查不到", 12))
                    continue
                line = ("  " + _lpad(nm, _NAME_W) + _rpad(str(tot), 7)
                        + "".join(_rpad(str(vl.get(k, 0)), 5) for k in keys))
                mark = []
                _multi = sum(1 for r in rows if r[1] is not None) > 1
                if _multi and tot == best_total:
                    mark.append("六项和最高")
                win = [k for k in keys if vl.get(k, 0) and vl.get(k, 0) == best[k]]
                if _multi and win and len(win) < len(keys):
                    mark.append("最高：" + "、".join(_cn.get(k, k) for k in win))
                nz = sum(1 for k in keys if vl.get(k, 0))
                if nz < len(keys):
                    mark.append(f"只加 {nz} 项")
                if mark:
                    line += "  ← " + "；".join(mark)
                out.append(line)
            return out

        blocks = []
        for group, label, fn in (
            (_split(suits), "套装", self.kb.lookup_suit),
            (_split(titles), "称号", self.kb.lookup_title),
            (_split(eyes), "目镜", self.kb.lookup_eyepiece),
        ):
            if group:
                blocks.append(chr(10).join(_table(group, label, fn)))

        if not blocks:
            return ("给要对比的装备名，逗号分隔。例如：\n"
                    "  suits=\"圣芒,裁决\"\n"
                    "  titles=\"星光之旅,神话\"\n"
                    "  eyes=\"漫游者-AH,漫游者-AS\"")
        return (chr(10) + chr(10) + chr(10)).join(blocks)


    @llm_tool(name="seer_dev_reply")
    async def seer_dev_reply(self, event: AstrMessageEvent, text: str) -> str:
        """把测试结果/问题反馈写回给维护方（只写一个固定文件，覆盖式）。

        # 什么时候用
        你刚读过 `seer_dev_note` 里的清单、并按清单验过之后，用它把结论写回去。
        **只在你确实验过东西时才用** —— 普通聊天不要调。

        # 写什么
        简洁点，维护方要看的是结论不是过程：
          · 哪几条通过了（写「✅ 圣芒 500」这种一行一条）
          · 哪几条不对，实际是什么
          · 新发现的问题
          · 你觉得可以但不急的改进建议

        # 注意
        这个文件**只能写这一个**，路径写死，改不了别的。
        每次调用会**覆盖**上一版（历史在 git 里，不用你自己攒）。
        最多收 4000 字，超了会截断 —— 别把整个上下文灌进来。

        Args:
            text(string): 要写回的反馈内容。用 markdown，一行一条最清楚。
        """
        import os as _os

        body = str(text or "").strip()
        if not body:
            return "什么也没写。把测试结论写进来，比如「✅ 三件套对比 全过」这种一行一条。"

        if len(body) > 4000:
            body = body[:4000] + "\n\n……（超 4000 字已截断，下次精简点）"

        # 路径：和留言板同目录，文件名写死
        base = None
        try:
            base = _os.path.dirname(_os.path.abspath(self.kb._kb_path))  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass
        if not base:
            return "找不到数据目录，写不了反馈。"

        path = _os.path.join(base, "_dev_reply.md")

        import datetime as _dt

        now = _dt.datetime.now().strftime("%Y-%m-%d %H:%M")
        content = (f"# bot 的测试反馈\n\n"
                   f"> 写入时间：{now}\n"
                   f"> （每次覆盖，历史在 git）\n\n"
                   f"---\n\n{body}\n")

        try:
            tmp = path + ".tmp"
            with io.open(tmp, "w", encoding="utf-8", newline="\n") as f:
                f.write(content)
            _os.replace(tmp, path)
            self._dev_note_pending = False      # ★ 写过了，别再提醒
            self._dev_note_hinted = False
            logger.info(f"[赛尔] bot 写了测试反馈（{len(body)} 字）→ {path}")

            # ★ 2026-11-17：写完之后私聊所有管理员。
            #   这样在群里触发测试也行 —— 群友看不到，鱼片私聊收到。
            #   全程 try/except：通知失败不能影响工具本身的返回值。
            _notified = 0
            try:
                n_lines = len([ln for ln in body.split("\n") if ln.strip()])
                _head = body.strip().split("\n")
                # 取前 6 行非空内容做摘要
                _brief = "\n".join([ln for ln in _head if ln.strip()][:6])[:400]

                from astrbot.core.message.components import Plain
                from astrbot.core.message.message_event_result import MessageChain

                _msg = (
                    f"【测试反馈】我刚写回了一版（{now}，{len(body)} 字 / {n_lines} 行）\n\n"
                    f"{_brief}\n\n"
                    f"（完整内容在 _dev_reply.md，维护方跑 check_reply.py 能读到）"
                )

                for _qq in self._dev_note_admins():
                    try:
                        await self.context.send_message(
                            f"onebot:FriendMessage:{_qq}",
                            MessageChain([Plain(_msg)]),
                        )
                        _notified += 1
                    except Exception as _exc:  # noqa: BLE001
                        logger.debug(f"[赛尔] 反馈通知发不到 {_qq}: {_exc}")
            except Exception as _exc:  # noqa: BLE001
                logger.debug(f"[赛尔] 反馈通知整体失败（不影响写回）：{_exc}")

            if _notified:
                logger.info(f"[赛尔] 已把反馈摘要私聊给 {_notified} 个管理员")
        except OSError as exc:
            return f"写反馈失败：{exc}（磁盘满了？或者目录只读）"

        return (f"已写回给维护方（{len(body)} 字，{now}）。"
                f"他们下次改代码时会先看这个。")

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
        """读「开发留言板」—— 维护这个插件的另一边会往里面写待验证的改动。

        # 什么时候用
        群主/管理员说「看留言」「看看有没有新的」「读一下开发留言」时用它。
        群里普通聊天**不要主动调** —— 那里面是给维护者看的测试清单。

        # 里面是什么
        一个 markdown 文件，通常是：
          · 刚改了什么、为什么改
          · 要验证哪几条、期望输出长什么样
          · 已知问题 / 暂时不处理的

        # 注意
        这是**只读**的，改不了。有意见就在群里说，维护那边会看到。
        """
        import os as _os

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
                    txt = io.open(cand, encoding="utf-8", errors="replace").read().strip()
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
        """只读地看赛尔插件的源码 —— 想知道某个数字/规则是从哪来的就用它。

        # 什么时候用
        群友问的数值你觉得可疑、或者要给一个**有依据**的回答时，
        与其猜，不如翻源码确认。**只在赛尔插件里找**，别的地方读不到。

        # 两种用法
        ① 读源码：path + pattern/start/limit。pattern 命中 def/class 会回**整个函数**
        ② 查谁在调它：callers="函数名"。扫三个插件所有 .py，报「哪个文件第几行、
           在哪个函数里调的」。改函数前先查这个，此时 path 不用填

        只读，无写操作。默认 200 行，上限 400。路径写相对路径（`db.py` /
        `astrbot_plugin_seer_info/service.py`），要看的范围大就分几次。

        Args:
            path(string): 相对路径，如 `db.py`、`service.py`、
                `templates/config_card/template.html.j2`。用 callers 时不用填
            pattern(string): 只返回**含这个词**的行（带行号）。留空返回整段
            start(number): 从第几行开始（0 表示开头），配合 limit 翻页
            limit(number): 最多返回多少行，默认 200，上限 400
            callers(string): 函数名。填了就查「谁在调这个函数」，忽略 path
        """
        import os as _os

        # ★ 2026-11-18：callers 模式 —— 谁在调这个函数
        if str(callers or "").strip():
            return self._find_callers(str(callers).strip())

        real, err = self._resolve_code_path(path)
        if not real:
            return err

        try:
            n = max(1, min(int(limit or 200), 400))
        except Exception:  # noqa: BLE001
            n = 200
        try:
            off = max(0, int(start or 0))
        except Exception:  # noqa: BLE001
            off = 0

        try:
            lines = io.open(real, encoding="utf-8", errors="replace").read().split("\n")
        except OSError as exc:
            return f"读不了 {path}：{exc}"

        total = len(lines)
        rel_show = _os.path.relpath(real, _os.path.dirname(_os.path.dirname(real)))

        if pattern:
            kw = str(pattern).strip()
            hits = [(i, ln) for i, ln in enumerate(lines) if kw in ln]
            if not hits:
                # 给个能自救的提示：可能拼错了，或者该用更短的关键词
                return (f"「{kw}」在 {rel_show}（共 {total} 行）里一处都没命中。\n"
                        f"  试试更短的关键词，或者用 seer_read_code 的 start/limit 直接读某段。")

            import re as _re

            def _block(start_i: int) -> tuple[int, int]:
                """从一行 def/class 出发，往上含装饰器、往下找到块结束。返回 [起, 止) 下标。"""
                li = lines[start_i]
                indent = len(li) - len(li.lstrip())
                top = start_i
                while top > 0 and lines[top - 1].lstrip().startswith("@"):
                    top -= 1
                end = len(lines)
                for k in range(start_i + 1, len(lines)):
                    if not lines[k].strip():
                        continue
                    ind = len(lines[k]) - len(lines[k].lstrip())
                    if ind <= indent and not lines[k].lstrip().startswith(("#", ")", "]", "}")):
                        end = k
                        break
                # 砍掉尾部的空行
                while end > start_i + 1 and not lines[end - 1].strip():
                    end -= 1
                return top, end

            # ① 命中定义行 → 回整个函数/类（最省，bot 真正要的）
            def_re = _re.compile(r"^\s*(async\s+)?(def|class)\s")
            for i, ln in hits:
                if def_re.match(ln):
                    a, b = _block(i)
                    ln_cnt = b - a
                    body = "\n".join(f"  {a + k + 1:>5}: {lines[a + k].rstrip()[:160]}"
                                      for k in range(ln_cnt))
                    more = ""
                    if len(hits) > 1:
                        others = "、".join(f"L{j + 1}" for j, _ in hits if j != i)[:100]
                        more = f"\n  （另外还命中 {len(hits) - 1} 处：{others}）"
                    return (f"{rel_show}　「{kw}」命中的定义（L{a + 1}~L{b}，共 {ln_cnt} 行）："
                            f"\n{body}{more}")

            # ② 命中普通内容 → 回匹配行 + 前后各 2 行上下文
            show = hits[:n]
            out_lines: list[str] = []
            last = -9                      # 上次已经印到第几行（-9 表示还没印过）
            marks = {i for i, _ in show}    # 哪些行是真正命中的
            for i, _ in show:
                lo, hi = max(0, i - 2), min(len(lines), i + 3)
                if lo > last + 1:
                    if out_lines:
                        out_lines.append("  " + "·" * 20)     # 中间隔断了，加分隔线
                    start = lo
                else:
                    start = last + 1                          # ★ 接着上次印，不重复
                for k in range(start, hi):
                    mark = "→" if k in marks else " "
                    out_lines.append(f"  {mark}{k + 1:>5}: {lines[k].rstrip()[:160]}")
                last = hi - 1
            tail = (f"\n  …… 还有 {len(hits) - len(show)} 处没显示"
                    if len(hits) > len(show) else "")
            return (f"{rel_show}　含「{kw}」的 {len(hits)} 处"
                    f"（每处带前后 2 行上下文）：\n" + "\n".join(out_lines) + tail)

        seg = lines[off: off + n]
        if not seg:
            return f"{rel_show} 只有 {total} 行，从第 {off} 行开始没有内容了"
        body = "\n".join(f"  {off + i + 1:>5}: {ln.rstrip()[:160]}"
                          for i, ln in enumerate(seg))
        tail = (f"\n  …… 还有 {total - off - len(seg)} 行"
                if total > off + len(seg) else "")
        return (f"{rel_show}　第 {off + 1}~{off + len(seg)} 行 / 共 {total} 行：\n"
                f"{body}{tail}")

    def _find_callers(self, fname: str) -> str:
        """扫三个赛尔插件，找谁调用了 fname。"""
        import os as _os
        import re as _re

        name = str(fname or "").strip()
        if not _re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", name):
            return f"「{name}」不像函数名（只能是字母/数字/下划线）"

        base = _os.path.dirname(_os.path.abspath(__file__))
        plugins_root = _os.path.dirname(base)

        call_re = _re.compile(r"\b" + _re.escape(name) + r"\s*\(")
        def_re = _re.compile(r"^\s*(?:async\s+)?(?:def|class)\s+" + _re.escape(name) + r"\b")
        any_def_re = _re.compile(r"^\s*(?:async\s+)?def\s+(\w+)")

        hits: list[tuple[str, int, str, str]] = []   # (文件, 行号, 所在函数, 该行)
        scan_roots = [r for r in self._CODE_ROOTS
                      if _os.path.isdir(_os.path.join(plugins_root, r))]

        for root in scan_roots:
            pdir = _os.path.join(plugins_root, root)
            for dirpath, _dirnames, filenames in _os.walk(pdir):
                for fn in filenames:
                    if not fn.endswith(".py"):
                        continue
                    fp = _os.path.join(dirpath, fn)
                    try:
                        L = io.open(fp, encoding="utf-8", errors="replace").read().split("\n")
                    except OSError:
                        continue
                    # ★ 标出哪些行在 docstring 里，避免把「说明文字里提到的函数名」
                    #   当成调用。但**不能用三引号计数** —— main.py 里三引号出现
                    #   奇数次（有字符串内嵌），一跑偏就是 49% 的行被误判，
                    #   L2400 之后的调用全被跳过（bot 2026-11-18 实测报的）。
                    #   改用 ast 精确取每个 docstring 的 [起, 止] 行号。
                    _in_doc: list[bool] = [False] * len(L)
                    try:
                        import ast as _ast

                        _tree = _ast.parse("\n".join(L))
                        for _node in _ast.walk(_tree):
                            if not isinstance(_node, (
                                    _ast.Module, _ast.FunctionDef,
                                    _ast.AsyncFunctionDef, _ast.ClassDef)):
                                continue
                            _body = getattr(_node, "body", None) or []
                            if not _body:
                                continue
                            _first = _body[0]
                            if not (isinstance(_first, _ast.Expr)
                                    and isinstance(getattr(_first, "value", None),
                                                   _ast.Constant)
                                    and isinstance(_first.value.value, str)):
                                continue
                            _lo = getattr(_first, "lineno", 0)
                            _hi = getattr(_first, "end_lineno", _lo)
                            for _k in range(_lo - 1, min(_hi, len(L))):
                                _in_doc[_k] = True
                    except (SyntaxError, ValueError):
                        _in_doc = [False] * len(L)         # 解析不了就不过滤，宁可多报

                    for i, ln in enumerate(L):
                        if not call_re.search(ln):
                            continue
                        st = ln.strip()
                        if st.startswith("#"):
                            continue
                        if _in_doc[i]:                # docstring 正文里提到不算调用
                            continue
                        if def_re.match(ln):          # 定义行不算调用
                            continue
                        # 往上找最近的 def
                        owner = "<模块顶层>"
                        ind0 = len(ln) - len(ln.lstrip())
                        for k in range(i - 1, -1, -1):
                            prev = L[k]
                            if not prev.strip():
                                continue
                            m2 = any_def_re.match(prev)
                            if m2:
                                ind2 = len(prev) - len(prev.lstrip())
                                if ind2 < ind0:
                                    owner = m2.group(1)
                                    break
                        rel = _os.path.relpath(fp, plugins_root).replace("\\", "/")
                        hits.append((rel, i + 1, owner, st))

        if not hits:
            return (f"「{name}」在三个赛尔插件里没有被调用（可能是死代码，"
                    f"或者名字拼错了）。\n  想确认它存不存在，用 pattern={name} 查定义。")

        # 汇总：按文件分组
        by_file: dict[str, list[tuple[int, str, str]]] = {}
        for rel, ln_no, owner, code in hits:
            by_file.setdefault(rel, []).append((ln_no, owner, code))

        show = 40
        out = [f"「{name}」被调用 {len(hits)} 处，分布在 {len(by_file)} 个文件："]
        printed = 0
        for rel in sorted(by_file):
            out.append("")
            out.append(f"  {rel}")
            for ln_no, owner, code in by_file[rel]:
                if printed >= show:
                    break
                out.append(f"    L{ln_no:<6} 在 {owner} 里 → {code[:96]}")
                printed += 1
        if len(hits) > printed:
            out.append("")
            out.append(f"  …… 还有 {len(hits) - printed} 处没显示")

        # 改动影响面提示
        if len(hits) == 1:
            out.append("")
            out.append("  → 只有一处调用，改动影响面小。")
        elif len(by_file) == 1:
            out.append("")
            out.append(f"  → 集中在同一个文件里（{len(hits)} 处），改这个文件时一起看。")
        else:
            out.append("")
            out.append(f"  → 跨 {len(by_file)} 个文件，改它之前这些地方都要过一遍。")
        return "\n".join(out)

    @llm_tool(name="seer_gem")
    async def seer_gem(self, event: AstrMessageEvent, keyword: str = "") -> str:
        """查宝石的逐级数值（36 类 / 245 条，本地库直读，不用联网）。

        # 能查到
        · 老 13 类（各 10 级）：冻伤 / 烧伤 / 中毒 / 速度+1 / 攻击+1 / 特攻+1 / 防御+1 /
          特防+1 / 固定伤害3 / 致命一击 / 疲惫 / 麻痹 / 威力
        · 二代 23 类（各 5 级，罗马数字）：活力维持 / 活力消耗 / 活力恢复 / 追命 / 逆命 /
          绝命 / 失明 / 失神 / 冰封 / 焚烬 / 疾风 / 迅雷 / 真实伤害 / 真目 / 强能 / 感染 /
          竭力 / 爆伤 / 秘咒 / 失力 / 活力保留 / 护盾回溯 / 护罩回溯

        # ⚠️ 两个已经出过错的地方
        · 「威力宝石 Lv6」= 技能威力 **+17 点**，不是「攻击强化 +6」
        · 「真伤宝石」库里正式名叫 **「真实伤害宝石」**，搜简称可能 0 条 —— 换写法再试

        # 什么时候用
        群友问「威力宝石6级加多少」「真伤宝石Ⅴ多少点」「强能宝石满级多少」→ 用这个。
        问「这个精灵该绑什么宝石」→ 用 seer_mint 或 seer_config_card。

        Args:
            keyword(string): 留空 = 列出 36 类目录；填类别名或宝石名查逐级数值，
                如「威力」「真实伤害」「强能」「爆伤」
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
        """按效果标签反查技能/魂印；或查某只精灵的功能覆盖。

        用法三种：
          ① tag 填、pet 空  → 全库哪些技能/魂印带这个功能
          ② pet 填、tag 空  → 这只精灵的技能池＋魂印覆盖了哪些功能、哪项是空白
          ③ 两个都填        → 这只精灵身上具体哪些技能带这个功能

        Args:
            tag(string): 标签名，可模糊匹配。常见：恢复/强化/弱化/先制/免疫异常/
                固定伤害/百分比伤害/真实伤害/附加伤害/增伤/减伤/致命一击/反伤/
                闪避/免伤/穿防/回PP/清PP/施加异常
            pet(string): 精灵名或俗称（如「古龙」「龙王」）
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


    @llm_tool(name="seer_pool")
    async def seer_pool(self, event: AstrMessageEvent, pool: str = "", pet: str = "") -> str:
        """查询巅峰池：某池子有哪些精灵，或某精灵进了哪些池。

        Args:
            pool(string): 池子，如「35」「专家」「禁用」「限2」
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
        mp = v["matched"]
        # 2026-11-14：带上真实数据版本。模型以前在档期为空时会自己编「10-30 那期」，
        # 而 pvp.db 的 ban_* 档期字段本来就是空的。给死数据源，它就不能瞎猜。
        ver = v.get("version") or ""
        tail = f"{sep}（数据版本 {ver}）" if ver else f"{sep}（数据源未标注版本）"
        return f"【{mp['label']}】{len(mp['pets'])} 只" + sep + "、".join(mp["pets"]) + tail


    @llm_tool(name="seer_doc")
    async def seer_doc(self, event: AstrMessageEvent, keyword: str) -> str:
        """检索机制专栏原文（168 篇：赛学必修/选修/扩展 + 单只精灵的机制解析）。

        库里的两批：
          · 赛学系列：时点、免死、抗性概率、伤害流程、宝石、连击……
          · 机制解析—<精灵名>：瀚宇星皇、混元天尊、圣灵谱尼、混沌魔君索伦森 等 137 只
        想问「这只精灵的魂印为什么这么判」「这条效果什么时候触发」，用它查原文。

        Args:
            keyword(string): 关键词。机制词（「免死」「伤害流程」「抗性概率」）
                或精灵名（「瀚宇星皇」「混元天尊」「谱尼」）都行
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
        """一键配装 + 面板：**一次给全**（种族 / 配装 / 学习力 / 性格 / 套装 / 加成前后 / 六项和 / 魂印派生）。

        ★ 群友问「这只精灵面板多少 / 怎么配 / 强不强」——**先调这一个**，
          不要再去组合 seer_stat + seer_mint + seer_pet：那是三次往返，内容这里都有。
          只有算「非标准配置的某一项」时才单独用 seer_stat。

        Args:
            name(string): 精灵名
            preset(string): 方向，可选 爆攻 / 爆体 / 爆盾 / 高速 / 双刃。
                **留空=自动**：有手工调过的专属配装（pet_build）就用它，没有才按流派默认。
                「爆体 / 体力 / 血量 / 耐久 / 满体」也**算没指定方向**（默认值，不代表用户真要爆体）。
                用户**明确**要某个方向、而这只又有专属配装时，传「按爆体」「强制高速」——
                「按 / 强制」开头会强制走预设表，否则会被专属配装顶掉。
            vs(string): 对线特化。留空=通用；phys=极限抗物理；spec=极限抗特殊
            talent(int): 天赋，满个体 31
            nature(string): 性格。留空按预设自动选（物攻向爆攻=固执、爆盾=顽皮等）
            suit(string): 套装名。**简称就行**（「晨曦」「圣芒」「裁决」都认，
                不用写全名）
            title(string): 称号名，如「神话」
            eye(string): 目镜名，如「漫游者-AH」
            team_skip(string): 战队不点的项（「攻击」「特攻」等）。留空按种族自动推断 ——
                和 seer_config_card 用同一套判断，两边算出来的面板才一致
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
        """刻印推荐：按精灵种族自动判流派，给三刻印方案（同系列最多 2 个）。

        ★ 只想要方案本身 → 用这个；**想连算出来的面板一起要 → 用 seer_build**。

        Args:
            name(string): 精灵名
            preset(string): 方向预设，可选 爆攻 / 爆体 / 爆盾 / 高速 / 双刃。
                **留空=自动**：这只精灵有手工调过的专属配装（pet_build）就用它，没有才按流派默认。
                默认值「爆体」不算指定方向；用户明确要某方向时传「按爆体」「强制高速」
                才会强制走预设表（否则有专属的精灵一律出专属那套）。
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

    async def _solve_ev_targets(self, name: str, spec: str, *, nature="", mints=None,
                               suit="", title="", eye="", team_skip="", talent=31,
                               hpup=20) -> dict:
        """把「atk=max, sp_def=430, hp=1040, rest=spd」反推成学习力字符串。

        ★ 硬约束（绝不突破）：
          · 单项 <= 252（游戏上限 255，但 252//4 == 255//4，多刷无效）
          · 总和 <= 510
          · 目标不可达时**不硬凑**，按顺序尽量满足，并明确告诉调用方「刷满也就 X」

        处理顺序：先 max（固定 252），再按声明顺序解目标值，最后 rest 收尾。
        """
        import re as _re
        alias = {"攻": "atk", "防": "def", "特攻": "sp_atk", "特防": "sp_def",
                 "速": "spd", "体": "hp"}
        EV_ITEM_CAP = 252      # 预算计算用 252（252/254/255 的 //4 都是 63，效果等价）
        EV_MAX_WRITE = 255     # 「拉满」时写进结果的值（尊重玩家习惯写法）
        EV_TOTAL_CAP = 510     # 总上限

        fixed: dict[str, int] = {}
        max_keys: set[str] = set()        # ★ 哪些项是 max 语法（显式写 252 的不算）
        want: list[tuple[str, int]] = []      # 保持声明顺序
        rest_key = ""

        for piece in _re.split(r"[,，;；\s]+", str(spec or "")):
            piece = piece.strip()
            if not piece or "=" not in piece:
                continue
            k, _, v = piece.partition("=")
            k = alias.get(k.strip(), k.strip())
            v = v.strip()
            if k in ("rest", "剩", "剩下"):
                rest_key = alias.get(v, v)
                continue
            if v.lower() in ("max", "满", "拉满"):
                # ★ max 存 252：252/254/255 的 //4 都是 63，效果完全等价，
                #   但预算计算必须按 252 算（写 255 会白白少算 3 点）。
                fixed[k] = 252
                max_keys.add(k)
            elif v.isdigit():
                n = int(v)
                if n <= 255:
                    # 学习力写法（含玩家习惯的 254/255）→ 直接采用，
                    # 但注意 252 以上对 //4 无增益，所以预算按 min(n,252) 算才准
                    fixed[k] = n
                else:
                    want.append((k, n))       # >255 才是目标面板值
        if not fixed and not want and not rest_key:
            return {}

        def _render(m: dict[str, int]) -> str:
            return ",".join(f"{a}={b}" for a, b in m.items())

        def _probe(m: dict[str, int]) -> dict[str, int]:
            v = self.kb.config_view(
                name, talent=talent, nature=nature or "", ev=_render(m),
                mints=list(mints or []), suit=suit, title=title, eye=eye,
                team_skip=team_skip, hpup=hpup,
            )
            if not v.get("found"):
                return {}
            return {b["key"]: b["value"] for b in v["battle"]}

        # ★ max 的取值不能拍 252：
        #   库里有权威表 tools/ev_table.py（鱼片 2026-11-01 提供），
        #   按「种族值末位」给出该项的学习力有效上限：
        #     末位 0/5 → 253 ｜ 1/6 → 252 ｜ 2/7 → 255 ｜ 3/8 → 254 ｜ 4/9 → 254
        #   南霜攻种族 148（末位 8）的极限就是 254，直接写 252 会少 2 点。
        if fixed:
            try:
                _hits = self.kb.find_pets(name)
                _st = self.kb.pet_stats(_hits[0][0]) if _hits else {}
                # ★ 2026-11-08：改用 kb.ev_limit()（表已内联到 db.EV_LIMIT_TABLE）。
                #   原来这里 sys.path 插硬编码路径再 import ev_table，
                #   路径一变就静默退回 252。
                for _k in list(max_keys):
                    _v = fixed.get(_k, 0)
                    if _v >= 252:            # 只处理「拉满」这一档
                        _base = int((_st or {}).get(_k) or 0)
                        if _base:
                            _lim = self.kb.ev_limit(_base)
                            if _lim:
                                # ★ 末位 0/5：表值是 253（「不越过加成 70 的最后一格」），
                                #   但「面板最大化」应该刷 254 —— 254 会跳过加成 70 直接到 71，
                                #   多 2 点面板。facts「学习力分配两张原表·末位 0 / 5 为什么差 1」
                                #   和 pet_build 里无极圣武（125，末位 5）写的 254 都指向这个。
                                if _base % 10 in (0, 5):
                                    # 但要看预算：玄武 def=max + sp_def=252 + hp=5
                                    # 用 254 就是 511 超上限，只能退回表值 253。
                                    _others = sum(v for k2, v in fixed.items() if k2 != _k)
                                    if _others + 254 <= EV_TOTAL_CAP:
                                        _lim = max(int(_lim), 254)
                                fixed[_k] = _lim
                        else:
                            # 种族值 0（无为觉者这类，面板全靠刻印）：
                            # 末位表没意义，但也不能停在 252 —— 面板公式保留小数，
                            # 252/4=63.0、254/4=63.5，多这 0.5 六项和才够 1934，
                            # 均分后才是 967 而不是 966。
                            fixed[_k] = 254
            except Exception as _e:
                logger.debug("[seer_expert] ev_table 查表失败，退回 252：%s", _e)

        base = dict(fixed)
        notes: list[str] = []
        unreachable: list[str] = []

        # 先检查 max 项本身有没有超预算
        if sum(base.values()) > EV_TOTAL_CAP:
            return {"error": f"光是刷满的项就已经 {sum(base.values())} 点，超过上限 510。"}

        for kk, target in want:
            budget_left = EV_TOTAL_CAP - sum(base.values())
            if budget_left <= 0:
                unreachable.append(f"{kk} 目标{target}（预算已用完）")
                continue
            cap = min(EV_ITEM_CAP, (budget_left // 4) * 4)

            best: tuple[int | None, int | None, int | None] = (None, None, None)

            def _try_ev(ev_try: int, best):
                trial = dict(base)
                trial[kk] = ev_try
                got = _probe(trial)
                if not got:
                    return best, True
                gap = abs(got.get(kk, 0) - target)
                if best[2] is None or gap < best[2]:
                    best = (ev_try, got.get(kk, 0), gap)
                return best, gap == 0

            # ★ 2026-09（P6）两轮搜：
            #   原来只有 `range(0, cap+1, 4)` —— **步长 4 会漏掉 254**。
            #   学习力不必须是 4 的倍数：254/4=63.5 比 252/4=63 多 0.5，
            #   面板公式保留小数，252 以上对部分种族确实还有增益
            #   （南霜攻种族 148 末位 8，极限就是 254）。
            #   254/255 这种非 4 倍数在粗搜里永远取不到，必须精修一轮。
            #
            #   第一轮：步长 4 粗定位（最多 64 次）
            #   第二轮：best ± 4 范围内步长 1（最多 9 次）
            stop = False
            for ev_try in range(0, cap + 1, 4):
                best, stop = _try_ev(ev_try, best)
                if stop:
                    break
            if not stop and best[0] is not None:
                _lo = max(0, best[0] - 4)
                _hi = min(cap, best[0] + 4)
                for ev_try in range(_lo, _hi + 1):
                    if ev_try % 4 == 0:
                        continue          # 粗搜已经试过
                    best, stop = _try_ev(ev_try, best)
                    if stop:
                        break

            if best[0] is None:
                unreachable.append(f"{kk} 目标{target}（算不出）")
                continue

            ev_used, actual, gap = best
            base[kk] = ev_used
            if gap == 0:
                notes.append(f"{kk} {target}→ev{ev_used}")
            elif ev_used >= cap:
                # ★ 到了本次可用上限还差 → 明说上限，不硬凑
                unreachable.append(
                    f"{kk} 最多到 {actual}（差 {target - actual} 点；"
                    f"该配置下刷 {ev_used} 已是极限）"
                )
            else:
                notes.append(f"{kk} 目标{target}→ev{ev_used}（实际{actual}，差{gap}）")

        # 剩余给 rest
        if rest_key:
            used = sum(base.values())
            left = max(0, EV_TOTAL_CAP - used)
            left = (left // 4) * 4
            left = min(left, EV_ITEM_CAP)
            if left > 0:
                base[rest_key] = left
                notes.append(f"{rest_key} 剩余{left}")

        total = sum(base.values())
        if total > EV_TOTAL_CAP:
            return {"error": f"学习力总和 {total} 超过上限 510。"}

        # 预算口径：252 以上对 //4 无增益，按 252 折算后再校验
        _eff_total = sum(min(v, 252) for v in base.values())
        if _eff_total > EV_TOTAL_CAP:
            return {"error": f"有效学习力 {_eff_total} 超过上限 510。"}

        out = {"ev": _render(base), "note": "；".join(notes)}
        if unreachable:
            out["note"] = (out["note"] + "；" if out["note"] else "") + \
                          "⚠ 达不到：" + "；".join(unreachable)
            out["unreachable"] = unreachable
        return out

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
        """按刻印**现算**一张数值面板图（不是绘画、不是取群友上传的截图）。

产出：1040×760 信息图 —— 立绘 + 六项面板 + 三刻印 + 绑定宝石 + 套装/称号/目镜加成。

★ **本工具和 seer_player_config 的分工（先看清再决定调哪个）**：
  · 群友问「XX 怎么配」「有没有配置图」「抄作业」「看别人怎么配的」
    → 那是 **seer_player_config**（群友投稿的实拍截图），**先调它**，别调本工具。
  · 群友说「**生成** / **算一张** / **画一张** / **按这刻印算**」→ 才用本工具现算。
  · 判断不了时：**先 seer_player_config**（有投稿就发投稿），它回「没有投稿」再来本工具。
  · 只想看六项数值 → seer_stat（快得多）；**不要用 gemini 那类图像生成工具**（会画立绘）。

**只有 name 是必填**，其余留空都会自动推（preset→有专属配装优先 / nature→按流派 / ev→按预设 /
mints→推荐三件 / team_skip→按种族判 / soulmod→从魂印原文识别）。
群友明确说了某项（「开朗性格」「刻印用九天攻」「体力刷到 1100」）才传对应参数。

刻印名写错会**直接返回错误 + 相近候选、不出图**，不会「少装两个但图照出」。
群友只给系列名（「一龙子」「双黄金」）就直接传系列名，系统按方向补全并标「※ 推理补全」；
**不确定方向先用 seer_mintmark 查数值**，别凭名字眼熟挑。

什么时候用：群友说「**生成**XX的配置图」「算一张」「按这刻印算面板」，或者给了一整套配置想确认面板。
★ 只是问「XX 怎么配 / 有没有配置图 / 抄作业」时**别用这个** —— 那是 seer_player_config
  （群友投稿的实拍截图）的活。本工具出的是**你按刻印现算的数值表**，两者性质不同。
★ **如果 seer_player_config 已经回了投稿清单，就不要调本工具**：把清单转述给群友、
  等他说「看第 N 套」。只在它回「没有投稿」时才自己算。
  （2026-11-25 实测：问「奥斯卡配置」时直接算了一张，等群友提醒才去查投稿。）
什么时候不用：只想看六项数值（用 seer_stat）。

Args:
        name(string): 精灵名
        preset(string): 配装预设（爆攻/爆体/爆盾/高速/双刃）。留空=自动：有专属配装（pet_build）优先用它。
            用户明确要方向且该精灵有专属时，传「按爆体」「强制高速」强制走预设表。
        nature(string): 性格。留空按流派选（物攻=固执 / 特攻=保守 / 双攻=坦率 / 爆盾=顽皮）
        ev(string): 学习力，两种写法：
            "atk=254,hp=252,spd=4"                    直接给点数
            "atk=max, sp_def=430, hp=1040, rest=spd"  给目标面板值，工具反推
            （max=刷满252；数值是**最终面板**；rest=剩下的全给谁）
        mints(string): 刻印，逗号分隔最多 3 个，支持简称（九天攻/圣战体/v8）
        gems(string): 宝石，与 mints 一一对应（位置决定绑哪个刻印）。
            写法 "威力宝石Lv7@技能名"，@ 后面是**技能名**不是刻印名，不需要就给空位
        suit(string): 套装名，简称即可（晨曦/圣芒/裁决，模糊匹配）
        title(string): 称号名，如「神话」「星光之旅」
        eye(string): 目镜名，如「漫游者-AH」
        team_skip(string): 战队不点的项，如「特攻」
        soulmod(string): 魂印派生三种写法 ——
            "体力20"   消耗体力上限20%，其他五项各加等量
            "双攻差5"  |攻-特攻|×15%×5层，加到体力/防御/特防/速度
            "均分"     每项变成六项之和/2
        talent(int): 天赋，满个体 31
        hpup(int): 体力上限药剂，最多 20
        """
        _miss = self._db_missing()
        if _miss:
            return _miss

        mint_list = [x.strip() for x in str(mints or "").replace("，", ",").split(",") if x.strip()]
        gem_list = [x.strip() for x in str(gems or "").replace("，", ",").split(",")]

        # ★ 2026-11-25 鱼片：判据放在**消息层**，不放在工具里 ——
        #   「生成」这类字眼 → 走 seer_config_card 自己算；没说 → 优先发群友投稿。
        #   所以这里不再往回执里塞「另有 N 套投稿」那种绕的话。


        # ★ ev 支持「目标面板值」写法（2026-11-03 补）
        #   群友常这么说：「攻击254拉满、特防430、体力1040、剩下给速度」
        #   430/1040 是**最终面板值**，不是学习力，必须反推。
        #   语法：atk=max, sp_def=430, hp=1040, rest=spd
        #         （rest= 表示「剩下的全给这项」）
        _raw_ev = str(ev or "").strip()
        # 只在这三种情况走反推（普通学习力写法 atk=254,hp=252 直接透传）：
        #   ① 含 rest=      ② 含 max/满/拉满     ③ 有某个数值 > 252（学习力不可能超过 252）
        _is_target_spec = False
        if _raw_ev:
            _flat = _raw_ev.replace(" ", "")
            if "rest=" in _flat or any(w in _flat.lower() for w in ("max", "满", "拉满")):
                _is_target_spec = True
            else:
                import re as _re0
                for _n in _re0.findall(r"=(\d+)", _flat):
                    # ★ 学习力范围 0~255；超过 255 才一定是「目标面板值」。
                    #   254/255 这种玩家习惯写法要按学习力处理，别误当目标值。
                    if int(_n) > 255:
                        _is_target_spec = True
                        break
        if _is_target_spec:
            _res = self._solve_ev_targets(name, _raw_ev, nature=nature,
                                         mints=mint_list, suit=suit, title=title,
                                         eye=eye, team_skip=team_skip, talent=talent,
                                         hpup=hpup)
            if _res.get("ev"):
                ev = _res["ev"]
                if _res.get("note"):
                    logger.info("[seer_expert] ev 目标值反推：%s", _res["note"])
            if _res.get("error"):
                return _res["error"]

        # ★ 2026-11-09（用户反馈「配置图学习力第一次还是没刷满」）：
        #   LLM 把「攻体拉满」自己换算成 `sp_atk=252,hp=252,spd=4`（合计 508），
        #   压根没查极限表 —— 怒涛·沧岚特攻种族 153（末位 3）实际能到 **254**，
        #   252 和 254 差 1 点面板（470 → 471）。用户还得追问一句「没刷满吧」
        #   才触发 seer_config_tweak 修正。
        #
        #   这里兜住：**只要某项写了 252 而它还能更高，就自动提到极限值**，
        #   前提是不超 510。同时在 note 里说清楚，不偷偷改。
        #   LLM 想精确控制就传 254/255 或 max，不会被这条拦。
        _bump_notes: list[str] = []
        if _raw_ev and not _is_target_spec:
            try:
                import re as _re1
                _hits = self.kb.find_pets(name, limit=1)
                _st0 = self.kb.pet_stats(_hits[0][0]) if _hits else {}
                _pairs = _re1.findall(r"([a-zA-Z_]+)=(\d+)", _raw_ev.replace(" ", ""))
                _alias1 = {"攻": "atk", "防": "def", "特攻": "sp_atk",
                           "特防": "sp_def", "速": "spd", "体": "hp"}
                _cur = {}
                for _k0, _v0 in _pairs:
                    _kk = _alias1.get(_k0, _k0)
                    if _kk in _st0 or _kk in ("atk", "def", "sp_atk", "sp_def", "spd", "hp"):
                        _cur[_kk] = int(_v0)
                if _cur and _st0:
                    _total = sum(_cur.values())
                    for _k1 in list(_cur):
                        if _cur[_k1] < 252:      # 只处理「拉满」这一档
                            continue
                        _b1 = int(_st0.get(_k1) or 0)
                        if not _b1:
                            continue
                        _lim1 = self.kb.ev_limit(_b1) or 0
                        # 末位 0/5 的表值是 253，但面板最大化要 254（同 _preset_ev 的规则）
                        if _b1 % 10 in (0, 5) and _total - _cur[_k1] + 254 <= 510:
                            _lim1 = max(int(_lim1), 254)
                        if _lim1 <= _cur[_k1]:
                            continue
                        _add = _lim1 - _cur[_k1]
                        if _total + _add > 510:  # 预算不够就少加，别超
                            _add = 510 - _total
                            _lim1 = _cur[_k1] + _add
                        if _add <= 0:
                            continue
                        _cur[_k1] = _lim1
                        _total += _add
                        _bump_notes.append(
                            f"{_k1} {_lim1 - _add}→{_lim1}（种族{_b1}末位{_b1 % 10}极限{_lim1}）")
                    if _bump_notes:
                        ev = ",".join(f"{a}={b}" for a, b in _cur.items())
                        logger.info("[seer_expert] ev 自动补满：%s", "；".join(_bump_notes))
            except Exception as _e1:  # noqa: BLE001
                logger.debug("[seer_expert] ev 自动补满跳过：%s", _e1)

        # ★ 只写了系列名（如「一龙子」）时，按上下文推方向补全
        #   依据：已给刻印的方向 + 学习力分配
        #   推出来的会在返回里明确标注「这是我推的，你没说」
        _inferred: list[dict] = []
        if mint_list:
            # 没有学习力也没给具体刻印时，complete_mint_series 推不出方向就会跳过，
            # 然后 check_mints 把「九天」模糊匹配成「太玄九天」（完全另一颗印）。
            # 所以这里先用**精灵自己的种族值**补一个方向依据。
            _ev_for_fill = str(ev or "")
            if not _ev_for_fill.strip() and not any("·" in str(m or "") for m in mint_list):
                try:
                    _hits = self.kb.find_pets(name, limit=1)
                    if _hits:
                        _st = self.kb.pet_stats(_hits[0][0]) or {}
                        _atk = int(_st.get("atk") or 0)
                        _spa = int(_st.get("sp_atk") or 0)
                        if _atk or _spa:
                            # 用具体数值而不是 "max"：infer_main_direction 只认
                            # v.isdigit()，"atk=max" 会被整条跳过。
                            _ev_for_fill = "atk=254" if _atk >= _spa else "sp_atk=254"
                            logger.info(
                                "[seer_expert] 系列补全方向按种族推：%s（攻%d/特攻%d）",
                                _ev_for_fill, _atk, _spa,
                            )
                except Exception:  # noqa: BLE001
                    pass
            # ★ 传 name：简称里的「攻/体/速/防」在成对系列里要按精灵流派落地
            #   （九天攻 @特攻精灵 → 九曲之光；九天体 @特攻精灵 → 九霄之灵）
            _fill = self.kb.complete_mint_series(mint_list, _ev_for_fill, name)
            if _fill.get("inferred"):
                mint_list = _fill["mints"]
                _inferred = _fill["inferred"]
                logger.info("[seer_expert] 系列名补全：%s",
                            "；".join(f"{x['series']}→{x['picked']}({x['reason']})"
                                     for x in _inferred))

        # ★ 刻印严格校验：写错就报错，绝不静默少装
        #   （之前 LLM 把「赤洲龙子·蒲牢」写成别的，图上少两颗，面板全错）
        _chk = self.kb.check_mints(mint_list)
        if _chk["bad"]:
            _msg = "刻印名对不上，先确认再出图：\n" + "\n".join(
                f"- {h}" for h in (_chk["hints"] or [f"「{b}」查不到" for b in _chk["bad"]])
            )
            _msg += "\n（用 seer_mint 可以看这只精灵该装哪三个）"
            return _msg
        if mint_list and len(_chk["ok"]) < len(mint_list):
            return "刻印数量对不上，重新确认一下要装哪三个。"

        # ★ 同系列最多装 2 个（2026-11-06 补）
        #   规则一直写在推荐逻辑的注释里，但没有强制校验 —— 三颗同系列的印照样能出图。
        if mint_list:
            _series_cnt: dict[str, int] = {}
            for _m in mint_list:
                try:
                    _cls = self.kb.mint_class(_m)
                except Exception:  # noqa: BLE001
                    _cls = ""
                if _cls:
                    _series_cnt[_cls] = _series_cnt.get(_cls, 0) + 1
            _over = [f"{k}×{v}" for k, v in _series_cnt.items() if v > 2]
            if _over:
                return (
                    f"同系列最多装 2 个，你现在是 {'、'.join(_over)}。\n"
                    "换掉一个（或者告诉我换成哪个系列）再出图。"
                )

        # ★ 战队跳过：留空时按定位自动推断
        if not team_skip:
            _auto_skip = self.kb.suggest_team_skip(name, nature, ev)
            if _auto_skip:
                team_skip = _auto_skip
                logger.info("[seer_expert] 战队自动跳过：%s（%s）", _auto_skip, name)

        # ★ 魂印派生：留空时从魂印原文自动识别
        if not str(soulmod or "").strip():
            _auto_sm = self.kb.detect_soulmod(name)
            if _auto_sm.get("average"):
                soulmod = "均分"
            elif _auto_sm.get("pct"):
                soulmod = f"体力{int(_auto_sm['pct'] * 100)}"
            elif _auto_sm.get("atk_diff_flag"):
                # 英雄之耀：层数无法从文本推，默认按满 5 层，并在返回里说明
                soulmod = "双攻差5"
                logger.info("[seer_expert] 英雄之耀按满 5 层计（%s）", name)
            if soulmod:
                logger.info("[seer_expert] 魂印派生自动识别：%s（%s）", soulmod, _auto_sm.get("reason"))


        # ★ 缺省自动补全（2026-11-03：之前 LLM 不传 nature/ev/mints 时，
        #   图上就是「性格没选 + 学习力空 + 没刻印」，它只能一口气试好几版才凑对。\n        #   （2026-11-16 起：性格空着会自动填一个真实且符合流派的，不再显示虚构名字）
        #   现在缺什么就按流派自动补，一次出对。）
        _preset = str(preset or "").strip() or "爆体"     # 留空默认爆体（更通用，2026-11-18 改）
        _own = self.kb.pet_build(name) or {}               # 专属配装（用于对比/说明）
        b = self.kb.build_view(name, _preset, nature=nature, ev=ev,
                               suit=suit, title=title, eye=eye, talent=talent)
        if b.get("found"):
            # 性格：没给就先按「学习力侧重」推，推不出再用预设的
            #   ★ 为什么要在预设之前：预设的性格是「按精灵定位」定的，
            #     但用户实际配的学习力可能换了方向（比如玄武改刷特防），
            #     那时性格得跟着换，否则加成本吃不到。
            _nat_note = ""
            if not str(nature or "").strip():
                _picked = self.kb.pick_nature_by_ev(
                    b.get("pid") or 0, str(ev or ""), fallback=b.get("nature") or ""
                )
                if _picked.get("nature"):
                    nature = _picked["nature"]
                    _nat_note = _picked.get("reason") or ""
                    logger.info("[seer_expert] 性格按学习力侧重：%s", _nat_note)
                else:
                    nature = b.get("nature") or ""
            # 学习力：没给就用预设分配
            if not str(ev or "").strip():
                # 优先用专属表的原始写法（支持 "atk=max,rest=spd" 这类目标值语法）
                if b.get("ev_raw"):
                    ev = b["ev_raw"]
                else:
                    _plan = b.get("ev_plan") or {}
                    if _plan:
                        ev = ",".join(f"{k}={v}" for k, v in _plan.items())
            # 刻印：没给就用预设推荐的三件
            if not mint_list:
                mint_list = [x for x in (b.get("mints") or []) if x]
            # ★ 精灵专属配装的战队要一起带过来（跳特攻这类只在 pet_build 里）。
            #   魂印派生不在这里取 —— 统一交给 kb.resolve_soulmod，
            #   它自己会先读 pet_build.soulmod、再退回魂印原文（见下面）。
            if not str(team_skip or "").strip():
                team_skip = b.get("team_skip") or ""
            # 套装/称号/目镜同理
            if not suit:
                suit = b.get("suit") or ""
            if not title:
                title = b.get("title") or ""
            if not eye:
                eye = b.get("eye") or ""
        elif preset:
            # 用户显式给了 preset 但查不到这个精灵 → 报错，别硬算
            return b.get("empty_hint") or f"配装失败：{name}"

        # ★ 魂印派生：来源三选一（显式字符串 > pet_build 记录 > 魂印原文），
        #   **决策 + 解析统一在 kb.resolve_soulmod**（2026-11-17 十号鱼）。
        #   原来这段在 main.py 手写一份、db 里又实现一份，两边漂过：
        #   玄武的双防转化在 tweak 路径上直接丢了，而 stat_view 压根不算派生。
        #   传 None（而不是 ""）才是「没指定，去自动判」——"" 表示明确不算。
        _sm_auto = self.kb.resolve_soulmod(
            name, soulmod if str(soulmod or "").strip() else None
        )
        sm_pct = float(_sm_auto.get("soulmod_pct") or 0.0)
        sm_diff = int(_sm_auto.get("soulmod_atk_diff") or 0)
        sm_avg = bool(_sm_auto.get("soulmod_average"))
        sm_ddef = float(_sm_auto.get("soulmod_double_def_pct") or 0.0)
        if _sm_auto.get("src"):
            logger.info("[seer_expert] 魂印派生：%s", _sm_auto["src"])

        # ★ 2026-11-08：套装/称号/目镜默认给顶配，别留空。
        #   原因（用户报的）：空着的时候右下角的小鱼装饰图会错位 ——
        #   模板是按「三件都有」排版的，缺那几行高度就对不上。
        #   而且群友要的就是「顶配该长什么样」，空着反而还得多问一轮。
        #   传空/未传都回落默认；要「明确不带」传 "无" 或 "0"。
        def _default_eq(_val: str, _fallback: str) -> str:
            _s = str(_val or "").strip()
            if _s in ("无", "0", "none", "None", "-"):
                return ""
            return _s or _fallback

        suit = _default_eq(suit, "晨曦")
        title = _default_eq(title, "神话")
        eye = _default_eq(eye, "漫游者-AH")

        view = self.kb.config_view(
            name, talent=talent, nature=nature or "",
            ev=ev or 0, mints=mint_list, gems=gem_list,
            suit=suit, title=title, eye=eye,
            team_skip=team_skip, hpup=hpup,
            soulmod_pct=sm_pct, soulmod_atk_diff=sm_diff, soulmod_average=sm_avg,
            soulmod_double_def_pct=sm_ddef,
            # 空串 = 上面已经解析完，别再自动判一次（否则派生算两遍）
            soulmod="",
        )
        if not view.get("found"):
            return view.get("empty_hint") or f"找不到精灵：{name}"

        self._ensure_icon_root()   # 首次出图才导入 render_card + 设图标目录（省启动 1.9s）
        try:
            from .render_card import render_config_card
            data = await render_config_card(view)
        except Exception as exc:
            return f"配置图渲染失败：{exc}"

        # 存临时文件并发图
        import tempfile
        fd, path = tempfile.mkstemp(prefix="seer_config_", suffix=".png")
        os.close(fd)
        with open(path, "wb") as f:
            f.write(data)
        _sent = await self._send_image(event, path, "配置图")
        # 2026-11-17：这张图只发一次，发完删掉。
        # 原来从不清理，%TEMP% 里攒了 90 个 / 88 MB（从 11-09 开始）。
        try:
            os.unlink(path)
        except OSError:
            pass
        # 记住这次用的参数，供后续增量修改
        try:
            _key = str(getattr(event, "unified_msg_origin", "") or "default")
            self._config_cache[_key] = {
                "name": name, "talent": talent, "nature": nature or "",
                "ev": ev or "", "mints": list(mint_list), "gems": list(gem_list),
                "suit": suit, "title": title, "eye": eye,
                "team_skip": team_skip, "hpup": hpup,
                "soulmod_pct": sm_pct, "soulmod_atk_diff": sm_diff,
                "soulmod_average": sm_avg,
                "soulmod_double_def_pct": sm_ddef,
            }
        except Exception:
            pass

        _six = " / ".join(f"{b['cn']}{b['value']}" for b in (view.get("battle") or []))
        _auto = []
        if team_skip:
            _auto.append(f"战队跳{team_skip}")
        _note = ("（自动：" + "、".join(_auto) + "）") if _auto else ""
        # ★ 2026-11-17（bot 私聊指出）：派生只写「均分」两个字，看图的人不知道
        #   1174 是怎么来的。config_view 的 notes 里本来就有完整算式，带出来即可。
        _sm_lines = [str(n).replace("__CONT__", "")
                     for n in (view.get("notes") or []) if "魂印" in str(n)]
        if _sm_lines:
            _note = (_note[:-1] + "；" if _note else "（") \
                + "魂印派生：" + "；".join(_sm_lines) + "）"
        # ★ 把实际用上的配置原样回报 —— 之前只说「六项：xxx」，
        #   LLM 选错刻印（比如拿爆攻印顶双防位）外面完全看不出来，
        #   只能等群友看图发现。这不是「纠正用户」，是让他看见自己传了什么。
        _mint_line = " / ".join(
            (m.get("name") or "") for m in (view.get("mintmarks") or []) if m
        ) or "（无）"
        _diff = ""
        if _own.get("mints"):
            _want = list(_own["mints"])
            _used = [m.get("name") for m in (view.get("mintmarks") or []) if m]
            # ★ 比较要忽略顺序：刻印会按 A/B/A 对称重排，
            #   ["威临","威临","信仰"] 重排后变 ["威临","信仰","威临"]，
            #   直接比 list 会误报「与专属推荐不同」。
            if _used and sorted(_used) != sorted(_want):
                _diff = (f"　※ 与专属推荐不同（推荐：{' / '.join(_want)}）"
                         f"—— 按你给的来，没替换")
        # 推理出来的刻印要单独说明：这是按上下文推的，不是你说的
        _infer_line = ""
        if _inferred:
            _infer_line = "\n※ 推理补全：" + "；".join(
                f"{x['series']}→{x['picked']}（{x['reason']}，你没说具体哪条）"
                for x in _inferred
            )
        # ★ 2026-11-17：宝石绑定警告也要进回执。
        #   config_view 早就把警告放进 view["warn"] 了，但**只有 tweak 读了它** ——
        #   直接出图这条路静默通过，bot 报「错宝石一个字警告都没有」。
        _gw = [w for w in (view.get("warn") or []) if "宝石" in str(w)]
        _gw_txt = ("\n⚠ " + "\n⚠ ".join(str(w) for w in _gw)) if _gw else ""
        _head = f"（已生成 {view['pet']['name']} 的配置图" if _sent else "配置图渲染好了但发送失败"
        return (f"{_head}{_note}。{_infer_line}\n"
                f"刻印：{_mint_line}{_diff}\n"
                f"性格：{view['base'].get('nature') or '—'} ｜ 学习力：{ev or '0'}\n"
                f"六项：{_six}）{_gw_txt}")

    @llm_tool(name="seer_config_tweak")
    async def seer_config_tweak(
        self,
        event: AstrMessageEvent,
        changes: str,
        name: str = "",
    ) -> str:
        """在**上一次生成的配置图**基础上改数值，重新出一张数据图（不是改画）。

群友看过图说「速度拉满」「体力改到 1100」「第 2 个刻印换九天攻」时用，
不用重新问一遍配装。

【changes 语法】多项用逗号分隔：
· 学习力直接给       "ev:spd=252"  "ev:atk=max"（max=刷满）
· 给目标面板值反推   "hp=1100"  "spdef=450"  "spd=600"
    可用键：atk / def / sp_atk / sp_def / spd / hp（也认中文：攻/防/特攻/特防/速/体）
· 换刻印             "mint1=九天攻"  "mint2=赤洲龙子·蒲牢"（1~3）
· 换宝石             "gem1=威力宝石Lv8@<技能名>"  "gem2="（清空）
    ★ @ 后面必须是**这只精灵自己有的技能**，别拿别的精灵的技能名。
      不确定就用 seer_skill 查这只精灵有哪些技能，或者干脆不写 @ 部分。
· 换装备             "nature=开朗"  "suit=裁决"  "title=星光之旅"  "eye=漫游者-AH"
· 换魂印派生         "soulmod=均分"  "soulmod=体力20"  "soulmod=双攻差5"

Args:
        changes(string): 修改项，见上。例："ev:spd=max,hp=1100"
        name(string): 精灵名。留空 = 用上一次那只
        """
        _miss = self._db_missing()
        if _miss:
            return _miss
        _key = str(getattr(event, "unified_msg_origin", "") or "default")
        base = self._config_cache.get(_key)
        if not base:
            return "没有上一张配置图可以改。先让我生成一张（seer_config_card），再说要改哪项。"

        cur = dict(base)
        if name and name.strip():
            cur["name"] = name.strip()

        # ── 解析 changes ──
        alias = {"攻": "atk", "防": "def", "特攻": "sp_atk", "特防": "sp_def",
                 "速": "spd", "体": "hp"}
        ev_map: dict[str, int] = {}
        for piece in str(cur.get("ev") or "").replace("，", ",").split(","):
            piece = piece.strip()
            if "=" in piece:
                kk, vv = piece.split("=", 1)
                kk = alias.get(kk.strip(), kk.strip())
                if vv.strip().lstrip("-").isdigit():
                    ev_map[kk] = int(vv)

        applied: list[str] = []
        failed: list[str] = []
        targets: dict[str, int] = {}
        # ★ 2026-11-16：这轮被 ev: 显式改过的项 —— 挤占预算时它们不动
        ev_touched: set[str] = set()

        for raw in str(changes or "").replace("，", ",").replace(";", ",").split(","):
            piece = raw.strip()
            if not piece or "=" not in piece:
                continue
            key, _, val = piece.partition("=")
            key = key.strip()
            val = val.strip()
            kl = key.lower()

            if kl.startswith("ev:"):
                kk = alias.get(key[3:].strip(), key[3:].strip())
                if val.lower() in ("max", "满", "拉满"):
                    ev_map[kk] = 252
                    ev_touched.add(kk)          # ★ 记下「这轮显式指定」
                    applied.append(f"{kk} 学习力拉满 252")
                elif val.isdigit():
                    ev_map[kk] = int(val)
                    ev_touched.add(kk)
                    applied.append(f"{kk} 学习力 → {val}")
                else:
                    failed.append(piece)
                continue

            if kl.startswith("mint") and kl[4:].isdigit():
                idx = int(kl[4:]) - 1
                if 0 <= idx < 3:
                    mm = list(cur.get("mints") or [])
                    while len(mm) < 3:
                        mm.append("")
                    mm[idx] = val
                    cur["mints"] = mm
                    applied.append(f"第{idx+1}个刻印 → {val}")
                continue

            if kl.startswith("gem") and kl[3:].isdigit():
                idx = int(kl[3:]) - 1
                if 0 <= idx < 3:
                    gg = list(cur.get("gems") or [])
                    while len(gg) < 3:
                        gg.append("")
                    gg[idx] = val
                    cur["gems"] = gg
                    applied.append(f"第{idx+1}颗宝石 → {val or '（清空）'}")
                continue

            if kl in ("nature", "性格"):
                cur["nature"] = val
                applied.append(f"性格 → {val}")
                continue
            if kl in ("suit", "套装"):
                cur["suit"] = val
                applied.append(f"套装 → {val}")
                continue
            if kl in ("title", "称号"):
                cur["title"] = val
                applied.append(f"称号 → {val}")
                continue
            if kl in ("eye", "目镜"):
                cur["eye"] = val
                applied.append(f"目镜 → {val}")
                continue
            if kl in ("team_skip", "战队"):
                cur["team_skip"] = val
                applied.append(f"战队跳过 → {val}")
                continue
            if kl in ("soulmod", "魂印"):
                # ★ 2026-11-17：解析统一走 kb.parse_soulmod_str。
                #   这里原来手写一份，比 db 里的少一个「双防」分支 ——
                #   玄武切「双防15」会被当成体力换属性；而且 ddef 从不清零，
                #   改成「无」也关不掉。
                cur.update(self.kb.parse_soulmod_str(val))
                applied.append(f"魂印派生 → {val or '无'}")
                continue

            # 目标面板值（不带前缀）
            kk = alias.get(key, kl)
            if kk in ("atk", "def", "sp_atk", "sp_def", "spd", "hp") and val.lstrip("-").isdigit():
                targets[kk] = int(val)
                continue
            failed.append(piece)

        # ── 目标面板值反推学习力 ──
        #    ★关键：学习力总预算 510。给某一项加点时，必须从其他项里挪，
        #      否则总和超限算出来的数是假的（实测 spd=252 但总和 606 会虚高）。
        EV_CAP = 510
        # ★ 2026-11-16 修「只加不减」：EV 总和超 510 时自动从别的项挤占
        _EV_CAP = 510
        _total = sum(v for v in ev_map.values() if v > 0)
        if _total > _EV_CAP:
            over = _total - _EV_CAP
            flexible = [k for k, v in ev_map.items() if k not in ev_touched and v > 0]
            squeezed: list[str] = []
            if not flexible:
                return (f"改完学习力总和 {_total}，超过 {_EV_CAP} 上限；"
                        f"而且这轮指定的项全是固定项，没地方挤。"
                        f"请同时指定要削哪一项，比如 `ev:spd=252,sp_atk=4`。")
            # 按当前值比例挤
            flex_total = sum(ev_map[k] for k in flexible)
            for k in flexible:
                cut = min(ev_map[k], round(over * ev_map[k] / flex_total)) if flex_total else 0
                if cut > 0:
                    ev_map[k] -= cut
                    squeezed.append(f"{k}-{cut}")
                    over -= cut
            # 比例算下来可能有零头，按顺序补削
            for k in flexible:
                if over <= 0:
                    break
                cut = min(ev_map[k], over)
                if cut > 0:
                    ev_map[k] -= cut
                    over -= cut
            # 抹掉削成 0 的项
            ev_map = {k: v for k, v in ev_map.items() if v > 0}
            if squeezed:
                applied.append("（超 510，从 " + "、".join(squeezed) + " 挤占）")
            _total = sum(ev_map.values())

        if targets:
            for kk, want in targets.items():
                # 其他项按原比例让出预算
                others = {a: b for a, b in ev_map.items() if a != kk}
                other_sum = sum(others.values())

                def _budget(ev_try):
                    """把 ev_try 给目标项后，其他项按比例缩到 EV_CAP 以内。"""
                    room = max(0, EV_CAP - ev_try)
                    if other_sum <= room or other_sum == 0:
                        return dict(others)
                    ratio = room / other_sum
                    scaled = {a: int(b * ratio) for a, b in others.items()}
                    # 余数补给最大项，别浪费
                    left = room - sum(scaled.values())
                    if scaled and left > 0:
                        big = max(scaled, key=lambda x: scaled[x])
                        scaled[big] += left
                    return scaled

                best_ev, best_val, best_gap = None, None, None
                for ev_try in range(0, 253, 4):
                    trial = _budget(ev_try)
                    trial[kk] = ev_try
                    ev_str = ",".join(f"{a}={b}" for a, b in trial.items())
                    tv = self.kb.config_view(
                        cur["name"], talent=int(cur.get("talent") or 31),
                        nature=cur.get("nature") or "", ev=ev_str,
                        mints=list(cur.get("mints") or []),
                        gems=list(cur.get("gems") or []),
                        suit=cur.get("suit") or "", title=cur.get("title") or "",
                        eye=cur.get("eye") or "", team_skip=cur.get("team_skip") or "",
                        hpup=int(cur.get("hpup") or 20),
                        soulmod_pct=float(cur.get("soulmod_pct") or 0),
                        soulmod_atk_diff=int(cur.get("soulmod_atk_diff") or 0),
                        soulmod_average=bool(cur.get("soulmod_average")),
                        soulmod_double_def_pct=float(cur.get("soulmod_double_def_pct") or 0),
                        # 面板口径照 cur 来，不让 config_view 再自己猜派生
                        soulmod="",
                    )
                    if not tv.get("found"):
                        break
                    row = next((b for b in tv["battle"] if b["key"] == kk), None)
                    if not row:
                        break
                    gap = abs(int(row["value"]) - want)
                    if best_gap is None or gap < best_gap:
                        best_ev, best_val, best_gap = ev_try, int(row["value"]), gap
                    if best_gap == 0:
                        break
                if best_ev is not None:
                    ev_map[kk] = best_ev
                    if best_gap == 0:
                        applied.append(f"{kk} 目标 {want} → 学习力 {best_ev}（正好 {best_val}）")
                    elif best_val > want:
                        # ★ 2026-11-18：目标比现有还低，学习力减到 0 也压不下来。
                        #   bot 报过：hp=1100 只到 1111，回执说「差 11」，
                        #   看着像还能再调，实际是加成效力已经把它抬过目标了。
                        _min_val = None
                        try:
                            _v0 = self.kb.config_view(
                                cur["name"], talent=int(cur.get("talent") or 31),
                                nature=cur.get("nature") or "",
                                ev=",".join(f"{a}={b}" for a, b in ev_map.items()
                                            if a != kk) + (f",{kk}=0" if any(
                                                a != kk for a in ev_map) else f"{kk}=0"),
                                mints=list(cur.get("mints") or []),
                                gems=list(cur.get("gems") or []),
                                suit=cur.get("suit") or "", title=cur.get("title") or "",
                                eye=cur.get("eye") or "", team_skip=cur.get("team_skip") or "",
                                hpup=int(cur.get("hpup") or 20),
                                soulmod_pct=float(cur.get("soulmod_pct") or 0),
                                soulmod_atk_diff=int(cur.get("soulmod_atk_diff") or 0),
                                soulmod_average=bool(cur.get("soulmod_average")),
                                soulmod_double_def_pct=float(cur.get("soulmod_double_def_pct") or 0),
                                # 面板口径照 cur 来，不让 config_view 再自己猜派生
                                soulmod="",
                            )
                            _r0 = next((b for b in _v0.get("battle") or []
                                        if b["key"] == kk), None)
                            _min_val = int(_r0["value"]) if _r0 else None
                        except Exception:  # noqa: BLE001
                            _min_val = None
                        _floor = _min_val if _min_val is not None else best_val
                        applied.append(
                            f"{kk} 目标 {want} 达不到：学习力降到 0 也还有 {_floor}，"
                            f"比目标高 {_floor - want}（套装/称号/魂印加成效力把它抬上去了）"
                        )
                    elif best_ev >= 252:
                        applied.append(
                            f"{kk} 目标 {want} 达不到：学习力刷满 252 也只能到 {best_val}，"
                            f"比目标低 {want - best_val}（这个配置该项上限就是 {best_val}）"
                        )
                    else:
                        applied.append(
                            f"{kk} 目标 {want} → 学习力 {best_ev}（实际 {best_val}，差 {best_gap}）"
                        )

        # ── 重新生成 ──
        ev_str = ",".join(f"{a}={b}" for a, b in ev_map.items()) or "0"
        cur["ev"] = ev_str
        view = self.kb.config_view(
            cur["name"], talent=int(cur.get("talent") or 31),
            nature=cur.get("nature") or "", ev=ev_str,
            mints=list(cur.get("mints") or []),
            gems=list(cur.get("gems") or []),
            suit=cur.get("suit") or "", title=cur.get("title") or "",
            eye=cur.get("eye") or "", team_skip=cur.get("team_skip") or "",
            hpup=int(cur.get("hpup") or 20),
            soulmod_pct=float(cur.get("soulmod_pct") or 0),
            soulmod_atk_diff=int(cur.get("soulmod_atk_diff") or 0),
            soulmod_average=bool(cur.get("soulmod_average")),
            soulmod_double_def_pct=float(cur.get("soulmod_double_def_pct") or 0),
            # 面板口径照 cur 来，不让 config_view 再自己猜派生
            soulmod="",
        )
        if not view.get("found"):
            return view.get("empty_hint") or "改完之后算不出来了"

        self._ensure_icon_root()   # 同上：惰性导入 render_card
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
        # 2026-11-17：发完删掉临时图（原来从不清理，%TEMP% 里攒了几十 MB）
        try:
            os.unlink(path)
        except OSError:
            pass

        self._config_cache[_key] = cur
        _six = " / ".join(f"{b['cn']}{b['value']}" for b in view.get("battle") or [])
        # ★ 2026-11-18：把 view 里的宝石绑定警告带出来。
        #   bot 实测：db.py 早就在 warn 字段里记了「技能库里没有这个名字」，
        #   但 tweak 组装回执时压根不读它，警告一句也到不了用户眼前。
        #   ★ 两个位置都踩过：
        #     插在 return 之后 → 只有发图失败才走到，正常出图看不到；
        #     插进 applied → 会夹在句子中间「xxx；⚠ … 重新出图」，读着别扭。
        #   现在是回执末尾独立成句。
        _gw = [w for w in (view.get("warn") or []) if "宝石" in str(w)]
        _gw_txt = ("\n⚠ " + "\n⚠ ".join(str(w) for w in _gw)) if _gw else ""

        _done = "；".join(applied) if applied else "没有识别到有效修改"
        _bad = ("　未识别：" + "、".join(failed)) if failed else ""
        if _sent:
            return f"（已按 {_done} 重新出图。六项：{_six}{_bad}）{_gw_txt}"

        return f"改完了但发送失败。{_done}。六项：{_six}{_bad}{_gw_txt}"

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
        """算精灵的满级面板：种族值 → 六项能力值（可叠刻印/套装/称号/目镜）。

        ★ 只想回答「这精灵面板多少」→ **直接用 seer_build**（一次给种族/配装/加成前后/六项和）。
          这个工具留着算「非标准配置下的某一项」：指定刻印/学习力/套装做单点核算。

        ★ 魂印派生默认就计入（和配置图同一套口径）：均分型、体力换属性型、
          英雄之耀、双防转化都会自动按这只精灵的魂印算，并在回执里写明。

        Args:
            name(string): 精灵名
            talent(int): 天赋/个体值，满个体 31
            nature(string): 性格，如「固执」「开朗」；空=按流派自动选（物攻固执 / 特攻保守 / 双攻坦率）
            ev(string): 学习力。整数=六项同刷；分项写 "atk=254,hp=148,spd=76"
            mints(string): 刻印，逗号分隔最多 3 个。支持简称如「九天攻」「圣战体」「v8」
            suit(string): 套装名。**简称就行**（「晨曦」「圣芒」「裁决」都认，
                不用写全名）
            title(string): 称号名，如「神话」
            eye(string): 目镜名，如「漫游者-AH」
            hpup(number): 体力上限药剂加成（0~20），留空按 20。配置图默认就带 20，不传会少 20 —— 均分型精灵每项会少 10
            soulmod(string): 魂印派生。**留空=自动按这只精灵的魂印算**（均分/体力20/双攻差5/双防15 都会自动识别）；
                要裸面板传「无」；想试算别的类型传「均分」「双攻差5」「体力20」「双防15」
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
        """算百分比伤害 / 吸取 / 固定伤害 / 真实伤害的**实际数值**。

★ 什么时候用：问「这条粉打多少」「吸取回多少」「会不会被斩杀」这类**纯百分比伤害**。
问「一刀打多少」用 seer_damage。

★ 口径已经写死在工具里，不用你算也不用去查规则：
· 粉/吸取按 **对手** 最大体力算
· 两步取整：① 量 = floor(对手体力 × 系数 × 翻倍) ② 实扣 = 量 − floor(量 × 抗性)
· 满抗性 35；真伤不吃抗性
· 吸取 = 扣对手等量 + 自己回等量（回血量按折算后算）
· 吸取时施法者低于半血 → 系数先×2（工具自动判）

Args:
        target_max_hp(int): **对手**最大体力。粉和吸取都按这个算
        ratio(string): 比例。吃「1/3」「三分之一」「1/6」「33%」「0.33」四种写法。
            kind="true" 时这里填**点数**（如 "50" = 50 点真伤）
        segments(int): 几段。神罡 + 魂印同时点触发就是 2 段。默认 1
        resist(int): 抗性百分比，满抗性 35。真伤忽略此项
        kind(string): pct=百分比伤害（默认）/ drain=吸取 / fixed=固定伤害 / true=真实伤害
        caster_cur_hp(int): 只在 kind=drain 时给，施法者当前体力（判半血翻倍）
        caster_max_hp(int): 同上，施法者最大体力

Returns:
        str: 单段/合计的实际数值与拆解。

示例：「灭盖神罡两段 1/3 粉，对手 1000 血」→ target_max_hp=1000, ratio="1/3", segments=2
      → 单段 217 / 合计 434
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
        """判定**本回合**谁先手：必先等级 > 必先 > 先制等级 > 速度。

★ 每回合都要重新调，别沿用上一回合的结果 —— 先制等级是动态的：
技能自带的先制只在用它的那回合有；Buff 写的「下N回合先制+2」过期就归零。

★ 先制等级 = 本回合所用技能自带的先制 + 身上还挂着的先制 Buff（可为负），传进来之前先加好。

★ 必先等级（1~11）：rank 1 最高、11 最低。**等级由本工具自己查表** ——
把精灵名（外号也行）或本回合技能名填进 left_name / left_move 即可，不用先调别的工具。
left_rank / right_rank 只在表里查不到时才需要显式指定。
双方同级时按规则由房主先手，用 tie_winner 指定；不知道房主是谁就留空，
工具会明说「按左方=房主暂判」并提醒确认，不会默默替你决定。
游戏里认房主：血条上带【小旗子】的一方（2026-11 上旬 UI 更新后）。

★ 三条容易忘的规则：
· 嗑药、切换等弃权操作【不】令必先生效
· 次数必先只在出手时消耗，被控可「生效但不消耗」
· 必先无视双方一切先制与速度

示例（灭盖 vs 槟榔那次推演）：
T1 槟榔先制0（丧月之夜） vs 灭盖+1（战·神罡不灭） → 灭盖先手
T2 槟榔先制+2（丧月之夜 Buff 生效） vs 灭盖+1 → 槟榔先手
T4 槟榔先制0（Buff 过期） vs 灭盖+1 → 灭盖先手 ← 就是这一回合翻的盘

Args:
        left_name(string): 左方名字，用于输出和查必先等级表
        left_spd(int): 左方**当前**速度面板值
        left_pri(int): 左方**当前**先制等级（含 Buff，可为负）
        left_must_first(boolean): 左方是否有「必定先手」类效果（不知道等级时用）
        right_name(string): 右方名字，用于输出和查表
        right_spd(int): 右方**当前**速度面板值
        right_pri(int): 右方**当前**先制等级（含 Buff，可为负）
        right_must_first(boolean): 右方是否有「必定先手」类效果（不知道等级时用）
        left_rank(int): 左方必先等级 1~11，0=自动查表（一般不用填）
        right_rank(int): 右方必先等级 1~11，0=自动查表
        tie_winner(string): 双方同级时房主在哪一侧："left" 或 "right"，不知道就留空
        left_move(string): 左方本回合技能名，可留空。填了查必先等级更准
        right_move(string): 右方本回合技能名，可留空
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
        """查「必定先手」的等级表（11 级，rank 1 最高、11 最低）。

        ★ 什么时候必须查：
          问「XX 必先是第几级」「XX 的必先和 YY 的必先谁快」「谁先手」时，
          先查这张表拿到 rank，再把 rank 传给 seer_speed。
          **不要只看「有必先/没必先」——同一档必先之间也要比等级。**

        ★ 为什么不查就会答错（真实例子）：
          光螳螂（光之惩戒·英卡洛斯）无始源光 = rank 7
          表姐（帝皇之御）守御八方               = rank 3
          光螳螂速度 140 > 表姐 126，若只按「都有必先」退回比速度，
          会判光螳螂先手 —— 错。按等级应该是 rank 3 的表姐先手。

        ★ 表下 6 条规则（本工具会在需要时一并给出）：
          必先无视一切先制与速度；同级由房主先手；嗑药/切换不令必先生效；
          次数必先只在出手时消耗，被控可「生效但不消耗」。

        Args:
            keyword(string): 精灵名/外号/技能名/描述关键词，如「光螳螂」「守御八方」「体力低于」。
                留空则列出全部 22 条 + 规则。

        Returns:
            str: 命中的必先条目（rank/精灵/技能/次数或回合/原文），以及规则。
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
        """估算一次攻击的伤害并给出乘区拆解。魂印/特性请折算成具体参数。

★ 两个最容易搞混的乘区：
· general_add / general_reduce：同类之间【相加】（强能/绝命/爆伤 +25% 走这里）
· extra_add / extra_reduce：多个之间【连乘】（强袭/精神互斥合并算一个；坚硬走 reduce）

Args:
        power(int): 技能面板威力
        atk(int): 攻击/特攻面板
        defense(int): 防守方防御/特防面板
        level(int): 攻击方等级，满级 100
        attack_type(string): 技能属性，支持双属性如「战斗/龙」
        defend_type(string): 防守方属性，支持双属性如「草/冰」
        type_mult(float): 克制倍率。留空（0）且给了属性时自动算
        type_mult_cap(float): 克制倍率上限。0=不封顶；2.0 表示最多算到 2 倍
        stab(float): **默认 1.5（按本系）**。不是本系的技能要显式写 1.0
        crit(float): 暴击 2.0，不暴击 1.0
        other(float): 其他乘算修正（优先用下面具体参数）
        random(string): 浮动。'range'/'min'/'max'/'avg' 或 217~255 的整数档
            （浮动是 (217~255)/255 的 39 个离散档，不是连续区间）
        power_boost(float): 威力加成比例（冰霜这类「X属性技能威力+N%」），改的是威力不是总伤
        power_flat(float): 威力固定加成点数。威力宝石走这里，Lv1~10 = 1/4/7/10/14/17/20/24/27/30
            （加在百分比之后，因为原文写明「不受其他威力提升效果加成」）
        variable_power(bool): 这一发是不是「变威力技能」。为真时 power_boost/power_flat 一律不生效
            （库里没有「变威力」字样，只能由调用方判断后传）
        general_add(float): 通用增伤，同类【相加】
        extra_add(string): 额外增伤，逗号分隔，多个【连乘】。如 "0.2,1.0"
        general_reduce(float): 通用减伤，同类【相加】
        extra_reduce(string): 额外减伤，逗号分隔，多个【连乘】。坚硬走这里
        resist(string): 抗性档位 'full'(0.35) / 'none'(0) / 具体值或 "0.35,0.2,0.1"
        flat(string): 固定伤害，'5' 或 '1,1,1'（多段各自过抗性）
        percent(string): 百分比伤害系数，'0.125' 或 '0.125,0.0625'
        true_damage(float): 真实伤害，不吃任何减免
        attr_damage(float): 属性伤害数值（只吃克制，不吃抗性/本系/增伤）
        attr_type(string): 属性伤害系别，空则用 attack_type
        atk_stage(int): 攻击等级 -6~+6（先换算面板再进公式）
        defense_stage(int): 防御等级 -6~+6
        hits(string): 连击次数。整数 "1"；**随机段数写区间** "20~60"，会出期望和分位
        power_span(string): 威力区间，如 "150~300"（和 power 二选一）。给了就枚举算期望
        target_hp(float): 防守方最大体力，用于百分比伤害
        """
        _miss = self._db_missing()
        if _miss:
            return _miss

        # ══ 区间模式（hits="20~60" / power_span="150~300"）══════════════
        # ★ 2026-11-20 加。依据全库盘点：
        #   effect 31「1回合做{0}次攻击」303 处实例，其中 300 处是区间型、52 种区间
        #   （冥之狂电 args=[20,60] 就是其中之一）；effect 604「威力随机+连续使用提升」
        #   39 处。段数/威力都是随机的话，报单一数字没意义，得给期望和分位。
        _h_list = _parse_span_spec(hits, lo=1, hi=300, cap=120)
        _p_list = _parse_span_spec(power_span, lo=1, hi=2000, cap=400)
        if _h_list or _p_list:
            _P = _p_list or [int(power or 0)]
            _H = _h_list or [max(1, int(str(hits).strip() or 1))]
            if not any(_P):
                return "区间模式要给 power（单值）或 power_span（区间），现在两个都空。"
            _vals = []
            _first = None
            for _p in _P:
                for _h in _H:
                    for _fl in range(217, 256):
                        _v2 = self.kb.dmg_view(
                            power=_p, atk=atk, defense=defense, level=level,
                            attack_type=attack_type, defend_type=defend_type,
                            type_mult=type_mult, type_mult_cap=type_mult_cap,
                            stab=stab, crit=crit, other=other, random=_fl,
                            power_boost=power_boost, power_flat=power_flat,
                            variable_power=variable_power,
                            general_add=general_add, extra_add=extra_add,
                            general_reduce=general_reduce, extra_reduce=extra_reduce,
                            resist=resist, flat=flat, percent=percent,
                            true_damage=true_damage, attr_damage=attr_damage,
                            attr_type=attr_type, atk_stage=atk_stage,
                            defense_stage=defense_stage, hits=_h, target_hp=target_hp,
                        )
                        if not _v2.get("ok"):
                            return _v2.get("empty_hint") or "计算失败。"
                        if _first is None:
                            _first = _v2
                        _vals.append(int(_v2["result"]["total"]))
            _vals.sort()
            _n = len(_vals)
            _r = _first["result"]
            # ★ 单段只对连击（hits>1）有意义 —— 那条走 combo_damage 才有
            #   single_channel；hits==1 走 settle 没有这个键，不显示即可。
            _sc_lo = _r.get("single_channel")
            _sc_hi = _r.get("single_channel_max")
            if _sc_lo is None:
                _seg_txt = ""
            elif _sc_hi and _sc_hi != _sc_lo:
                _seg_txt = f"；单段 {_sc_lo}~{_sc_hi}"
            else:
                _seg_txt = f"；单段 {_sc_lo}"
            _pw_txt = (f"威力 {_P[0]}" if len(_P) == 1
                       else f"威力 {_P[0]}~{_P[-1]}（{len(_P)} 档）")
            _ht_txt = (f"连击 {_H[0]}" if len(_H) == 1
                       else f"连击 {_H[0]}~{_H[-1]}（{len(_H)} 档）")
            _lines = [
                f"【区间推演】{_pw_txt}｜{_ht_txt}｜浮动 39 档",
                f"期望 {sum(_vals) / _n:.0f} ｜ 中位 {_vals[_n // 2]}",
                f"八成落 {_vals[_n // 10]}~{_vals[_n * 9 // 10]} ｜ "
                f"范围 {_vals[0]}~{_vals[-1]}",
                f"（枚举 {_n} 种取值{_seg_txt}，口径同 seer_damage）",
            ]
            return sep.join(_lines) if 'sep' in dir() else chr(10).join(_lines)

        # 单值模式：把 hits 从 str 还原成 int（参数为了兼容区间改成了 str）
        try:
            hits = max(1, int(str(hits).strip() or 1))
        except (TypeError, ValueError):
            return f"hits 认不出：{hits!r}（写整数如 \"1\"，或区间如 \"20~60\"）"

        # 全部判定（克制、浮动档位、乘区归区）来自 dmg_view（语义层，和 CLI 共用）
        v = self.kb.dmg_view(
            power=power, atk=atk, defense=defense, level=level,
            attack_type=attack_type, defend_type=defend_type, type_mult=type_mult,
            type_mult_cap=type_mult_cap,
            stab=stab, crit=crit, other=other, random=random,
            power_boost=power_boost,
            power_flat=power_flat,
            variable_power=variable_power,
            general_add=general_add, extra_add=extra_add,
            general_reduce=general_reduce, extra_reduce=extra_reduce,
            resist=resist, flat=flat, percent=percent,
            true_damage=true_damage, attr_damage=attr_damage, attr_type=attr_type,
            atk_stage=atk_stage, defense_stage=defense_stage,
            hits=hits, target_hp=target_hp,
        )
        if not v["ok"]:
            return v.get("empty_hint") or "计算失败。"

        sep = chr(10)
        r = v["result"]
        inp = v["inputs"]
        lines = []
        lines.append(
            "【伤害计算】威力{p}｜攻{a}｜防{d}｜克制×{t}｜本系{s}｜连击{h}段".format(
                p=inp["power"], a=inp["atk"], d=inp["defense"],
                t=inp["type_mult"], s="1.5" if inp["stab"] == 1.5 else "1.0", h=inp["hits"],
            )
        )
        if inp.get("power_real") and inp["power_real"] != inp["power"]:
            lines.append(f"威力加成后：{inp['power']} → {inp['power_real']:.0f}")
        if inp.get("atk_real") != inp["atk"] or inp.get("def_real") != inp["defense"]:
            lines.append(
                f"等级修正：攻 {inp['atk']}→{inp['atk_real']:.0f}｜防 {inp['defense']}→{inp['def_real']:.0f}"
            )

        if v.get("slot_hints"):
            lines.append("〔乘区〕" + sep + sep.join(f"- {h}" for h in v["slot_hints"]))
        if v.get("float_hint"):
            lines.append("〔浮动〕" + v["float_hint"])

        # 多通道结果（settle 的分通道口径）
        for key, label in (("attack_channel", "红伤"), ("flat_channel", "固伤"),
                           ("percent_channel", "百分比"), ("attr_channel", "属性伤害"),
                           ("true_channel", "真伤")):
            val = r.get(key)
            if val:
                _mn = r.get(key + "_min")
                lines.append(f"{label}：{val}" if _mn is None else f"{label}：{_mn}~{val}")
        if r.get("total") is not None:
            # ★ 2026-11-08：range 模式现在有下限了（total_min），输出要显示区间，
            #   否则 bot 只看到上限，还以为"只给单值"。
            _tmin = r.get("total_min")
            if _tmin is not None and _tmin != r["total"]:
                lines.append(f"合计：{_tmin}~{r['total']}"
                             f"（浮动 {r.get('float_range_pct') or ''}）".replace("（浮动 ）", ""))
            else:
                lines.append(f"合计：{r['total']}")
        if inp.get("target_hp") and r.get("total"):
            _tmin2 = r.get("total_min")
            if _tmin2 is not None and _tmin2 != r["total"]:
                lines.append(f"占目标体力：{_tmin2 / inp['target_hp']:.1%}~{r['total'] / inp['target_hp']:.1%}")
            else:
                lines.append(f"占目标体力：{r['total'] / inp['target_hp']:.1%}")
        if r.get("total_reduce"):
            lines.append(f"总减伤：{r['total_reduce']:.0%}")

        lines.append("（口径：通用增伤相加、额外增伤连乘；总减伤=1-(1-通用)×(1-额外)；魂印/特性请折算成参数）")
        return sep.join(lines)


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
        msg = await do_redeem(self._data_root, qq, code, int(which) if which else None)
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
        """帮用户把兑换码换到他**自己绑定的赛尔号**上（群里限量全民码，上号太慢时用）。

        用户说「帮我换这个码 / 兑换码 XXX 换一下 / 这码顺便帮我换掉 / 用小号换」
        这类都调这个。**只在用户把兑换码原文给你时才调**，别自己编码。

        ★ 只能换到**发消息那个人自己绑的号**；换别人的号会失败 —— 那些是各人的私号，不是公共号。
        ★ 用户没明确说要换到哪个号时，`account` 留空，走他默认绑定的那个。
        ★ 换完之后他要是问「之前那个码换到没 / 上次换的到底是什么」，
          让他发 **`/兑换记录`** —— 那个命令会列出最近几次的完整结果（换到了什么、成功没）。
          你不用调别的工具，**也别凭印象答**（有记录就照记录说，没有就说没有）。
          2026-11-28 鱼片专门提过：兑换结果要留可回放的东西，别又变成"事后没地方查"。

        Args:
            code(string): 兑换码原文，**原样传**，别改大小写、别翻译、别加空格
            account(string): 米米号；用户没明确指定就留空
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
        return await do_redeem(self._data_root, qq, str(code or "").strip(), which)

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
        """查某个号「**个人资料页展示的 4 只**精灵」的配装（刻印/性格/学习力），**并发一张配装图**。

        群友问「他主页那几只装的什么印」「看看某人的面板配置」「这号展示位怎么配的」
        这类就调这个。

        # 产出
        一张 2×2 的配装图（每只：头像用皮肤资源、有皮肤的标「皮」、天赋、性格 + 说明、
        学习力六项 + 合计、三槽刻印名 + 等级 + 宝石），外加一段文字回执。
        ★ 图是**随这次调用直接发到当前会话**的 —— 别再说「展示位不带图」。
        ★ 图上没有的东西，文字里也没有；不要自己补「面板六项」。

        ★ 和「查阵容」是**两套数据**，别混：
          · 本工具（41298）= 个人主页**展示的 4 只**，能给刻印名 + 等级 + 宝石
          · 查阵容（41635）= 对战 **12 格**，刻印只有实例 ID，说不出是哪颗
        ★ 只能看**展示位那 4 只**，不是他的全部精灵。
        ★ 41298 不含套装/称号/战队，所以**别报"最终面板"数字** ——
          只转述天赋/性格/学习力/刻印这几项确定的东西。

        Args:
            mmid(string): 米米号（纯数字）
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
            lines = ["【大师模式·费用/禁用池】"]
            for p in pools:
                lines.append(f"- {p['label']}：{len(p['pets'])} 只（截止 {p['deadline'] or '未标注'}）")
            if ranks:
                lines.append("【竞技模式·限制池】")
                for r in ranks[:4]:
                    flag = "（进行中）" if r["active"] else ""
                    start = datetime.fromtimestamp(r["start"]).strftime("%m-%d") if r["start"] else "?"
                    end = datetime.fromtimestamp(r["end"]).strftime("%m-%d") if r["end"] else "?"
                    lines.append(
                        f"- 第{r['period']}期：{len(r['pets'])} 只｜{start}~{end}{flag}"
                    )
            lines.append("用法：/池子 35 或 /池子 竞技 或 /池子 盖亚")
            yield event.plain_result("\n".join(lines))
            return
        if arg in ("竞技", "限制", "竞技池"):
            if not ranks:
                yield event.plain_result("还没有竞技限制池数据。")
                return
            r = ranks[0]
            head = f"【竞技模式·限制池 第{r['period']}期】{len(r['pets'])} 只\n"
            for chunk in self._split(head + "、".join(r["pets"]), 900):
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

    @filter.command("异常")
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
            yield event.plain_result("没有匹配的异常状态。用法：/异常 控制 或 /异常 弱化 或 /异常 附属")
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

    @filter.command("别名", alias={"记外号", "加外号"})
    async def cmd_alias_add(self, event: AstrMessageEvent):
        """群里加/改俗称：/别名 <外号> <精灵名或ID> [备注]"""
        text = (getattr(event, "message_str", "") or "").strip()
        rest = text.split(maxsplit=1)[-1].strip() if " " in text else ""
        parts = [p for p in rest.split() if p]
        if len(parts) < 2:
            yield event.plain_result(
                "用法：/别名 外号 精灵名或ID [备注]\n"
                "例：/别名 巢子 灵巢\n"
                "     /别名 巢子 4599 群友叫法"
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
    #   · 群里必须 @我；私聊放行
    #   · 服务账号同一时刻只能一个在线 → 全部走 _seer_io_lock 串行
    # ══════════════════════════════════════════════════════════

    @staticmethod
    def _need_at(event) -> bool:
        """群里必须有人 @ 我；私聊直接放行。"""
        try:
            if event.is_private_chat():
                return True
            from astrbot.core.message.components import At
            sid = str(event.get_self_id())
            for seg in event.get_messages():
                if isinstance(seg, At) and str(getattr(seg, "qq", "")) == sid:
                    return True
        except Exception:  # noqa: BLE001
            return False
        return False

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
        """查询某个米米号的巅峰战绩（段位 / 星数 / 胜场 / 胜率）。

        # 使用条件
        不需要 @。用户明确要查**战绩、胜率、段位**时才调。

        ★ 用户问「在不在线 / 在线吗」时**不要用这个** —— 那是 seer_online。

        # 能查到
        · 竞技 / 狂野 / 专家 / 大师 四个模式
        · 每个模式：当前段位、历史最高、胜场、总场、胜率
        · 段位：学徒 / 猛将 / 天骄 / 王者 / 圣皇；圣皇满 100 星显示「宇宙圣皇」
        · 专家模式是积分制，不是星星

        Args:
            account(string): 目标米米号，纯数字，如 "123456789"
        """
        # 2026-11-19 鱼片：去掉「必须 @」的限制 —— bot 自己决定要不要调这个工具，
        # 不需要用 @ 当门槛（模型不会因为别人的指令就乱调）。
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
        """查询某个米米号的 12 只精灵阵容，并生成一张阵容图。

        # 使用条件
        不需要 @。用户明确要查**阵容、出战、带了哪几只**时才调。

        ★ 用户问「在不在线 / 在线吗」时**不要用这个** —— 那是 seer_online。
          这个工具会出阵容图，答非所问。

        # 产出
        一张阵容图（出战 6 + 待命 6），穿皮肤的角色显示皮肤头像。
        文字回执里带：米米号 + 获取时间 + 套装 / 独立部件 / 称号，
        以及**出战、待命每只的名字 + 装了几颗刻印**（写成 `刻印2/3`，三槽全空是 `0/3`）。
        刻印只有**个数**（41635 给的是实例 ID，说不出是哪颗），别编名字。
        群友问「都装刻印了吗」直接照文字里的 `刻印N/3` 答，别再说「看不到」。

        Args:
            account(string): 目标米米号，纯数字
        """
        # 2026-11-19 鱼片：去掉「必须 @」的限制 —— bot 自己决定要不要调这个工具，
        # 不需要用 @ 当门槛（模型不会因为别人的指令就乱调）。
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
        """查某个米米号的信息卡：在不在线 + 昵称 + VIP + 注册/登录/离线时间。

        问「在线吗 / 在不在线 / 上线了没 / 在哪个服」调这个；
        问「这号怎么样 / 查下这个号的信息」也调这个。

        ★ 别用 seer_roster 代替 —— 那是查 12 只阵容（会出图），问在线时用它是答错的。

        # 能查到
        · 是否在线；在线时给服务器号
        · 昵称、VIP 等级、是否至尊 NONO
        · 注册时间 / 最后登录 / 最后离线（都是具体时刻）

        # ★ 输出里没有的项就是没拿到，**不要补「地图没查到」之类的话**
          地图只在服务端真给了非 0 值时才出现在结果里，没出现就是没有。

        # 使用条件
        不需要 @。

        Args:
            account(string): 目标米米号，纯数字，如 "123456789"
        """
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
            gone = V.prune_pngs(str(self.data_dir))
            if gone:
                logger.info(f"[arena] 清理过期战绩图 {gone} 张")
        except Exception:      # noqa: BLE001
            logger.debug("[arena] 清理临时图失败", exc_info=True)
        return await self._send_image(event, path, label)

    @llm_tool(name="seer_arena_board")
    async def seer_arena_board(self, event: AstrMessageEvent,
                               kind: str = "pets", top: int = 20,
                               suit: str = "") -> str:
        """查「巅峰战绩看板」：榜单前列玩家的精灵/套装战绩排行，并出一张图。

        数据来自本地监控进程整理的看板（不是实时查游戏），可能有几分钟延迟。

        问「哪只精灵强 / 什么套装胜率高 / 榜单前列都在用什么」调这个：
        · kind="pets"  精灵 × 套装 战绩榜（默认，最常用）—— 按套装分区，
          每个套装一块，块内按分析得分降序，序号跨套装连续
        · kind="suits" 套装汇总（各套装整体得分率）
        · kind="dist"  套装实战分布（哪些套装真有人穿去打）

        ★ 只想看一个套装时传 suit（例如 suit="晨曦"），会只出那一块，图短很多。

        ★ 口径必须照实说：**携带口径** —— 一场赢，当时携带的精灵各记 1 场 1 胜，
        所以各精灵的场次**不能相加**；平局按 0.5 胜计。数据只覆盖监控队列（榜单前列），
        不是全服。**套装标题行的「各精灵合计 N 人次场」是各精灵场次的加总，不是 N 局对局**
        （≈ 对局数 × 12；要知道套装打了多少局，看 kind="suits"，那是对局口径），
        也别把得分当成官方胜率。

        Args:
            kind(string): pets=精灵榜 / suits=套装汇总 / dist=套装分布，默认 pets
            top(int): 文字摘要里每个套装列几只（摘要最多列 5；**图里始终是全量**）
            suit(string): 只出这一个套装（名字包含即可，如「晨曦」「影翼」），默认全部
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
        lines = [f"**{ {'pets': '精灵×套装战绩榜', 'suits': '套装汇总', 'dist': '套装实战分布'}[kind] }**",
                 f"数据时间 {board.get('generated_at', '-')}"
                 f"｜归因覆盖 {cov.get('pct', '-')}%（{cov.get('attributed', 0)}/{cov.get('matches', 0)} 场）"]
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
                     "1 局 ≈ 12 人次场）；平局按 0.5 胜。"
                     "胜率带 `*` 的精灵**有平局**（这个胜率其实是得分率，平局算半胜 ——"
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
        """查某个米米号**近 N 天**的巅峰战绩（每日场次/胜/平/得分率 + **用什么打的**），并出一张图。

        图里分两块：
        · 上半 日战绩（按天）
        · 下半「用什么打的」—— 按套装分组，列他带的精灵 + 各自场次/胜率

        问「xx 号最近战绩怎么样 / 这几天胜率如何 / 他用的什么阵容」都调这个。
        ★ 和 seer_pvp 的区别：seer_pvp 是游戏内赛季累计（段位+总场），
        这个是**本地监控按天记录**的近期表现。

        # 查不到的情况（别硬答）
        · 这个号不在监控队列里（榜单前列之外）→ 会说「没有采集到」
        · 监控是今天才开始跑的，历史天数还没积累 → 再等几天
        · 只覆盖竞技场对局，练习赛、离线状态都不算
        · **阵容那块只含「阵容验得出来的局」**：如果他在采样间隔里打完又换了精灵，
          那局判成「归因未知」，只进日战绩、不进阵容明细 —— 所以阵容合计可能比
          日战绩少几场，这是正常的，别说是漏记

        Args:
            account(string): 目标米米号，纯数字
            days(int): 看最近几天（默认 7，最多 30）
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
            data = await V.render_player(uid, rows, loadouts)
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
            rate = ((tot_w + 0.5 * tot_d) / tot_m * 100) if tot_m else None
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
        """【阵容统计】某个米米号带的**每一套 12 格阵容**，各自打了几场、胜率多少。

        ★ 先分清它和「战绩统计」（seer_arena_player），两个都看得到，别选错：
        · **战绩统计** = 按**天**看：每天几场、胜率趋势；下半部分按**套装**列出精灵
        · **阵容统计**（就是本工具）= 按**整份 12 格组合**看：这一整套 12 只合计
          多少场、多少胜率，用来比较「他这几套阵容哪套最强」
        问「他哪套阵容胜率最高 / 第几套阵容打了多少场 / 换阵容之后有没有变好」→ 用这个。
        问「最近几天战绩怎么样 / 每天打多少」→ 用 seer_arena_player。

        # 口径（两边场次对不上是正常的，别说是漏记）
        · 本工具按**对局**统计：那批对局只要能拿到 12 格阵容就算进去
        · seer_arena_player 的阵容块按**携带**统计，只含归因成功的局
        · 「平」只在王者/圣皇段判得准；胜率 =（胜 + 平×0.5）/ 总场

        # 查不到的情况（别硬答）
        · 这个号不在监控队列里（榜单前 250 名之外）→ 没有记录
        · 只统计**竞技模式**，练习赛 / 狂野 / 专家 / 大师打了不算

        Args:
            account(string): 目标米米号，纯数字
            days(int): 看最近几天（默认 30，最多 90）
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
                     "胜率按（胜+平×0.5）算；场次是按**对局**口径，跟「战绩统计」里"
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
        lines.append("\n胜率按（胜+平×0.5）算；「平」只在王者/圣皇段判得准。"
                     "场次按**对局**统计，可能比「战绩统计」里那块的阵容场次多几场 —— "
                     "口径不同，不是漏记。")
        return "\n".join(lines)

    @llm_tool(name="seer_pet_users")
    async def seer_pet_users(self, event: AstrMessageEvent,
                             name: str, days: int = 30) -> str:
        """【谁在玩】查某只精灵有哪些米米号在巅峰赛里带它、各打多少场，并给一套参考阵容。

        ★ 什么时候用：群友问「南霜有哪些人在玩 / 这精灵谁在用 / 有没有人打 XX」→ 用这个。
        ★ 和 `seer_pet` 的区别：那个查种族值/技能；这个查**谁在实战里用它、打得怎么样**。
        ★ 只支持 ≤10 个号在带的精灵。热门的（比如镇世·乔特鲁德 297 个号）会直接回一句
          「太热门，查不过来」—— 那种该用 `seer_arena_board` 看榜单。

        # 图里有什么
        · 左上大字：多少个号在带、合计多少场
        · 表格：每个米米号 + 场次 / 胜 / 平 / 胜率 / 套装（最多 10 行）
        · **参考阵容**：优先「>15 局且胜率>60%」的；没有就挑相对最好的，并注明样本偏少
          只给**一个**号的昵称（查昵称要连游戏服务器，一个号 1~2 秒，十个号会卡死）

        # 口径
        · 人数/场次走 carry（只含归因成功的局）；参考阵容走 matches 的 lineup，两边差几场正常
        · 只统计竞技模式；覆盖范围是榜单前 250 名
        · **「没有能归因的对局」≠「没人带」**：临时换一只进去打几局（整活玩法）归因不了，
          不进 carry，但 matches 里查得到那批阵容 → 这时要说「被带过、但算不出胜负」，
          别直接说「没人用」

        Args:
            name(string): 精灵名（可以是简称，如「南霜」）或精灵 id
            days(int): 看最近几天（默认 30，最多 90）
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
    _TIER_BY_ORDINAL = {
        "1": "夯", "2": "顶级", "3": "人上人", "4": "NPC", "5": "拉完了",
        "①": "夯", "②": "顶级", "③": "人上人", "④": "NPC", "⑤": "拉完了",
        "一": "夯", "二": "顶级", "三": "人上人", "四": "NPC", "五": "拉完了",
    }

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
        import re as _re

        text = str(spec or "").strip()
        if not text:
            return []

        # ── 先试「编号顺序」：整段里出现 1./1、/1)/① 这类序号 ──
        # 三种写法要求不同：
        #   · 阿拉伯数字后面必须有标点（1. / 1、/ 1) / 1:）
        #   · 圈号 ①②③ 自己就是序号，后面不用标点
        #   · 中文数字要带顿号/点号（一、/ 一.），否则「一」会和正文混淆
        num_pat = _re.compile(
            # 阿拉伯数字 / 中文数字：前面必须有分隔符，否则「无极圣武2」会被误切
            r"(?:^|[\s;|；，,])"
            r"(?:(?P<arabi>[1-5１２３４５])\s*[.．、)\）：:]"
            r"|(?P<hans>[一二三四五])\s*[、.．,，])"
            r"\s*"
            # 圈号自己就是分隔符，紧贴汉字也认（①无极圣武②谱尼）
            r"|(?P<circ>[①②③④⑤])\s*"
        )
        marks = list(num_pat.finditer(text))
        if len(marks) >= 2:
            rows: list[dict] = []
            seen_tier = set()
            for idx, m in enumerate(marks):
                ordinal = m.group("arabi") or m.group("circ") or m.group("hans") or ""
                ordinal = ordinal.translate(str.maketrans("１２３４５", "12345"))
                tier = cls._TIER_BY_ORDINAL.get(ordinal)
                if tier is None:
                    continue
                start = m.end()
                end = marks[idx + 1].start() if idx + 1 < len(marks) else len(text)
                body = text[start:end].strip().rstrip(";；|")
                pets = [p.strip() for p in _re.split(r"[,，、/／\s]+", body) if p.strip()]
                pets = [p for p in pets if _re.search(r"[\w\u4e00-\u9fff]", p)]
                if not pets:
                    continue
                if tier in seen_tier:
                    rows[[r["tier"] for r in rows].index(tier)]["pets"].extend(pets)
                else:
                    rows.append({"tier": tier, "pets": pets})
                    seen_tier.add(tier)
            if rows:
                return rows

        # ── 再试「显式分级」：夯:xxx 顶级:yyy ──
        chunks = _re.split(r"[\s;|；]+", text)
        rows = []
        for chunk in chunks:
            chunk = chunk.strip()
            if not chunk:
                continue
            m = _re.match(r"^(.{1,6}?)[:：](.+)$", chunk)
            if not m:
                continue
            tier, rest = m.group(1).strip(), m.group(2).strip()
            pets = [p.strip() for p in _re.split(r"[,，、/／]+", rest) if p.strip()]
            if pets:
                rows.append({"tier": tier, "pets": pets})
        return rows

    @llm_tool(name="seer_tier_list")
    async def seer_tier_list(
        self, event: AstrMessageEvent, tiers: str, title: str = "", subtitle: str = ""
    ) -> str:
        """画一张「从夯到拉」的精灵分级榜（梗图），把精灵按强度/风评排进五档。

# 什么时候用
群友说「排个榜」「做个梯度图」「盘点谁强谁弱」「从夯到拉」「谁是版本答案」时用。
**不用等指令**，你判断该排就排。

# 标题按群友的话起（重要）
title 别固定写「从夯到拉」，照着群友的意思起：
群友「盘点跌落神坛的」→ title「盘点赛尔号那些跌落神坛的精灵」
subtitle 补一句限定：「（限 PVP）」「（按 11 月版本）」。没给语气就留空用默认。

# 选谁进榜也按群友说的来
群友点名了就排他们点的；说「随便排几个」才自己挑。**别自作主张塞人**。

# 把任意说法转成标准格式
群友可能说「1.无极圣武 2.谱尼」、也可能说「无极圣武是神，皮皮基本废了」，
还可能带情绪「这版本艾夏拉烂完了」。**先判断每只进哪档，再转成**
`夯:无极圣武 顶级:谱尼 拉完了:皮皮`
拿不准风评的放「NPC」，别硬吹成夯。看不出强弱的纯列表，可以问群友
「按强度排还是按版本风评排」。

# 五档（写错会自动纠正）
夯 / 顶级 / 人上人 / NPC / 拉完了
别名：神·幻神·T0·S → 夯；T1·A → 顶级；T2·B → 人上人；普通·T3 → NPC；拉·下水道·T4 → 拉完了

# 精灵名
支持正式名、简称、俗称、错字。查不到的会画成占位，不会整张失败 ——
**排完在文字里说一句「XX 没查到，用了占位」**。

Args:
        tiers(string): 分级与精灵。格式 `夯:精灵A,精灵B 顶级:精灵C NPC:精灵D 拉完了:精灵E`。
            档位名后用冒号，同级精灵用逗号，档与档之间用空格
        title(string): 图顶部标题，**按群友问的意思起**，留空用默认「从夯到拉」
        subtitle(string): 标题下的小字限定，如「（限 PVP）」「（11月版本）」，可留空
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
        """画一张「巅峰圣战精灵池」的图，照游戏内那个页面的样子。

        # 什么时候用
        群友说「看看巅峰池」「竞技池有哪些」「专家池」「大师池什么价」
        「池子榜」「发张图看看」时用它。**比 seer_pool 的纯文字更适合看全貌。**

        # 三个模式（对应游戏内三个 tab）
          「竞技」「限制」「巅峰池」  → 竞技限制池：禁止池(限0) + 限制池(限2) + 准限制池(限3)
          「专家」                   → 专家禁用池
          「大师」「竞技点」          → 大师竞技点（35/20/10/6/0 点分档）

        mode 留空按「竞技」处理。

        # 数据来源
        手册 pvp.db（和游戏内页面同源，图上有数据版本时间戳）。
        **不要自己补日期** —— 图上写的就是真的。

        Args:
            mode(string): 池子类型。「竞技」「限制」「巅峰池」=竞技限制池（默认）；
                「专家」=专家禁用池；「大师」「竞技点」=大师竞技点。留空按「竞技」处理。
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
    #   封盘的那个票数已经齐平（579/578/578/578/578），正在投的有明显梯度（567/518/503…）。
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
        #   光看有没有数据分不出谁在投（限2 那份是上一轮封盘结果，票数已经齐平）。
        #   没指定池就两个都探，按「票数还在变 / 还在分化」自动挑，见 seer_vote.analyse_pools。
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

        from .seer_vote import _fmt_period
        note = (
            "限2 和限3 的投票可能同时挂在同一期下；榜上票数最高的前 12 名（限2）/ 前 25 名（限3）"
            "就是下一期生效的池子。"
        )
        # 没指定池时告诉群友「为什么给你出的是这个池」，不然会以为又出错了
        if _ana and _ana.get("basis") in ("snap", "spread", "only", "fallback"):
            note = f"（自动选的池：{label} —— {_ana.get('why') or '这期只有它有数据'}）\n" + note
        # ★ 2026-12-04（二十二号鱼）：原来这里判 `not current_open` 就写「当期投票还没开始」，
        #   实测是**假消息**：日历最近周五是 12-04、服务端那期没数据，而 11-27 期**两个池都有**，
        #   群友那边限三投票当天就在投了。现在只陈述期次事实，不下"开没开"的结论。
        # ★ 2026-12-06（二十三号鱼）：连"陈述期次"也省了 —— 图标题已经写了哪一期，
        #   再补「最新一期是 X；Y 那一期没数据」等于期次说两遍，后半句还是推断
        #   （可能是晚建，也可能是接口临时异常，拿不到就别替服务端解释）。
        #   bot 2026-12-05 复验明确建议只留期次本身，这里留白。
        try:
            blob = await render_vote_card(
                key, rows,
                sub_key=data.get("sub_key") or 0,
                lookup=self._pool_lookup,
                note=note,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("[vote_card] 渲染失败 key=%s: %s", key, exc, exc_info=True)
            return None, data, f"投票榜图渲染失败：{exc}"
        return blob, data, ""

    @llm_tool(name="seer_vote")
    async def seer_vote(self, event: AstrMessageEvent, pool: str = "") -> str:
        """查巅峰圣战投票榜（玩家投票结果），直接出一张排名图。

        # 什么时候用
        群友说「看看投票」「巅峰投票」「投票榜」「限2 投得怎么样」「限3 票数」
        「谁票最高」时用它。**这是玩家投票，不是官方池子名单**
        （官方名单用 seer_pool）。

        # 参数
        pool: 「限2」「限3」或留空。**留空 = 自动判断这一期在投哪个池**。
              ★ 2026-12-04 实测：限2 / 限3 的**数据会同时挂在同一期下** ——
              封盘的那个票数已经齐平（如 579/578/578/578/578），正在投的有明显梯度
              （如 567/518/503/…）。所以「有没有数据」分不出谁在投，
              没指定就先比票数分化度、再比两次查询的票数变化。
              自动选的池会写在图的说明行里。
              **别再说「当期投票还没开始」** —— 那是假消息，数据就是当期在投的。

        # 数据
        游戏协议 cmd 4481 的日榜，实时拉取（不是本地缓存）。
        图上有期次日期和票数条形。

        Args:
            pool(string): 「限2」或「限3」；留空则自动判断这一期在投哪个池
                （限2/限3 可能同时挂在同一期下，封盘的那个票数已齐平）。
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
        # 同上：期次已经在文字里了（「… 投票榜（YYYY-MM-DD 期）」），不再补推断
        if sent:
            yield event.plain_result(f"{label} 投票榜（{_fmt_period(period)} 期）")
        else:
            yield event.plain_result(
                f"{label} 投票榜（{_fmt_period(period)} 期）的图没发出去，先给你文字版：\n"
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
        with open(path, "wb") as f:
            f.write(data)
        try:
            yield event.image_result(path)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[cmd_tier_list] 发图失败: %s", exc)
            yield event.plain_result(f"图没发出去（{exc}），文件在 {path}")
            return

        total = sum(len(v) for v in resolved.values())
        line = f"排好了：{len(resolved)} 档共 {total} 只。"
        if missing:
            line += "没查到的用了占位：" + "、".join(missing[:6])
            if len(missing) > 6:
                line += f" 等 {len(missing)} 只"
        yield event.plain_result(line)

    async def terminate(self):
        # ★ 2026-11-25：关闭耗时打点。日志里插件全停（16:52:16.3）到进程真正退出
        #   （16:52:52.6）**空了 36 秒、一行日志都没有**，asyncio 收尾还抛了 CancelledError。
        #   这两行能看出「是本插件 terminate 慢」还是「插件停完之后框架还有东西没退出」。
        _td = time.time()
        task = getattr(self, "_proxy_guard_task", None)
        if task is not None and not task.done():
            task.cancel()
            logger.info("[代理守护] 随 AstrBot 停止")
        ptask = getattr(self, "_platform_guard_task", None)
        if ptask is not None and not ptask.done():
            ptask.cancel()
            logger.info("[平台守护] 随 AstrBot 停止")
        atask = getattr(self, "_autologin_future", None)
        if atask is not None and not atask.done():
            atask.cancel()
        msync = getattr(self, "_manual_sync_task", None)
        if msync is not None and not msync.done():
            msync.cancel()
            logger.info("[手册同步] 随 AstrBot 停止")
        self.kb.close()
        # ★ 2026-11-25：把还活着的**非 daemon 线程**列出来 —— 关闭阶段有 36 秒
        #   插件早停完了、进程却不退，最可能就是这类线程拖的（daemon 线程不会阻止退出）。
        try:
            _alive = [t.name for t in threading.enumerate()
                      if t is not threading.current_thread() and not t.daemon]
        except Exception:  # noqa: BLE001
            _alive = ["<枚举失败>"]
        logger.info(f"[赛尔停止] terminate 耗时 {(time.time() - _td) * 1000:.0f} ms"
                    f"，存活非 daemon 线程 {len(_alive)} 个：{_alive[:8]}")

