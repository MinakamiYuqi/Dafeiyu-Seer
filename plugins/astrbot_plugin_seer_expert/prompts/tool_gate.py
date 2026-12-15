# -*- coding: utf-8 -*-
"""请求层工具拦截（Tool Gating）—— **不裁剪工具列表**，只替换联网搜索工具的 handler。

## 2026-12-15 改版（与 gemini 对齐后的结论）

原来的做法是按 `classify_intent` 把 `seer_*` 工具裁成「核心 + 当前意图组」，
并把联网搜索工具从本轮 `req.func_tool` 里**删掉**。这两条都改了：

1. **不再按意图裁切**（`narrow_by_intent`、`CORE_SEER_TOOLS`、`INTENT_TOOL_GROUPS` 全删）：
   - 按消息动态改工具列表 = 每换一句问法就换一个 prompt 前缀 → 前缀缓存反复失效。
     `_re/踩坑档案.md` 坑 71（2026-11-28）：52 个工具 ≈ 25.7k token，裁一轮省 ~16k，
     但一次 miss ≈ 一次命中的 10 倍，切过去/切回来各亏一次；`tool_tuner` 因此被卸载。
   - 关键词分类也会漏：实测「帮我配一套圣灵谱尼」→ lookup → `seer_config_card` 被裁掉。
   - 所以工具列表保持**全量、固定顺序** → 前缀缓存稳定命中。

2. **联网搜索工具不删 schema，只换 handler（执行期拦截）**：
   - `name / description / parameters` 原样 → 前缀缓存不受影响；
   - 在本轮 ToolSet 里把它的 handler 换成 `_blocked_web_tool`：模型真调了也发不出
     任何网络请求，直接拿到一句「已拦截，请改用本地 seer_* 工具」；
   - 浅拷贝 ToolSet + 浅拷贝该工具，**绝不原地改共享的全局对象**。

★ 不要重新加回「按意图裁切」或「删联网工具 schema」—— 除非重算坑 71 的缓存账。
★ `tool_schema_mode` 保持 `full`（2026-12-15 评估：skills_like 每次调工具多一轮 LLM
  往返，重问那一步还会换成 param_subset，前缀也没稳）。
"""
from __future__ import annotations

import copy
import logging
from typing import Any

logger = logging.getLogger("astrbot_plugin_seer_expert.tool_gate")

# 联网搜索类工具名特征（小写匹配）
WEB_SEARCH_PATTERNS = (
    "web_search",
    "grok_web_search",
    "search_web",
    "internet_search",
    "online_search",
    "tavily",
    "duckduckgo",
    "serper",
    "bing_search",
    "google_search",
    "brave_search",
    "exa_search",
    "bocha_search",
)

#: 拦截桩返回给模型的文字（写具体点：告诉它下一步该调本地工具）
WEB_TOOL_BLOCKED_MESSAGE = (
    "【已拦截】当前为赛尔号话题，禁止联网搜索；请改用本地 seer_* 工具查询。"
)


async def _blocked_web_tool(event: Any = None, **kwargs: Any) -> str:
    """联网搜索工具的拦截桩 —— 框架按 `handler(event, **kwargs)` 调它。"""
    return WEB_TOOL_BLOCKED_MESSAGE


def is_web_search_tool(name: str) -> bool:
    low = (name or "").strip().lower()
    if not low:
        return False
    return any(pat in low for pat in WEB_SEARCH_PATTERNS)


def _clone_with_handler(tool: Any):
    """浅拷贝一个工具并替换 handler。失败返回 None（调用方按原样保留）。

    ★ FunctionTool 是 pydantic dataclass（非 frozen）：copy.copy 后改 `.handler`
      不动共享原对象。`handler_module_path` 等其它字段原样保留。
    """
    try:
        clone = copy.copy(tool)
        clone.handler = _blocked_web_tool
        return clone
    except Exception:      # noqa: BLE001
        return None


def apply_tool_gate(
    req: Any,
    *,
    is_seer: bool,
    strip_web: bool = True,
) -> dict[str, Any]:
    """对单次 `ProviderRequest.func_tool` 做**联网搜索工具的执行期拦截**。

    不动 schema（名字/描述/参数）、不动顺序、不删任何工具 —— 只把命中的联网工具
    换成一个浅拷贝，handler 指向拦截桩。非赛尔话题（is_seer=False）什么都不做。

    返回 `{"applied": bool, "intercepted_web": [...], "kept": 工具总数}`。
    """
    ft = getattr(req, "func_tool", None)
    if ft is None or not is_seer:
        return {"applied": False, "intercepted_web": [], "kept": 0}

    tools = getattr(ft, "tools", None)
    if not isinstance(tools, list) or not tools:
        return {"applied": False, "intercepted_web": [], "kept": 0}

    kept = []
    intercepted: list[str] = []

    for tool in tools:
        tname = str(getattr(tool, "name", "") or "")
        if strip_web and is_web_search_tool(tname):
            clone = _clone_with_handler(tool)
            if clone is not None:
                kept.append(clone)
                intercepted.append(tname)
                continue
        kept.append(tool)

    if not intercepted:
        return {"applied": False, "intercepted_web": [], "kept": len(tools)}

    # 构造新 ToolSet（绝不原地改共享对象）
    try:
        req.func_tool = type(ft)(tools=kept)
    except Exception:
        try:
            req.func_tool = type(ft)(kept)
        except Exception as exc:      # noqa: BLE001
            logger.debug("[tool_gate] 构造新 ToolSet 失败，跳过拦截: %s", exc)
            return {"applied": False, "intercepted_web": [], "kept": len(tools)}

    logger.info(
        "[赛尔门控] 联网工具换拦截 handler：%s（保留 %d 个工具）",
        ",".join(intercepted), len(kept),
    )
    return {"applied": True, "intercepted_web": intercepted, "kept": len(kept)}
