# -*- coding: utf-8 -*-
"""开发运维只读工具服务（从 main.py 抽离）：源码检索、AST 调用点扫描、留言板读写。"""
from __future__ import annotations

import ast
import datetime as _dt
import io
import os
import re
from typing import Iterable

CODE_ROOTS: tuple[str, ...] = (
    "astrbot_plugin_seer_expert",
    "astrbot_plugin_seer_info",
    "astrbot_plugin_seer_dsh",
)
CODE_EXTS: tuple[str, ...] = (".py", ".j2", ".html", ".json", ".md", ".txt", ".css", ".js")


def resolve_code_path(
    rel: str,
    plugin_base_dir: str,
    *,
    code_roots: Iterable[str] = CODE_ROOTS,
    code_exts: Iterable[str] = CODE_EXTS,
) -> tuple[str | None, str]:
    """把用户给的相对路径解析成白名单内的真实文件路径，防目录穿越与符号链接逃逸。"""
    raw = str(rel or "").strip().replace("\\", "/").lstrip("/")
    if not raw:
        return None, "给个路径，比如 db.py 或 service.py"
    if ".." in raw.split("/"):
        return None, "路径里不能有 .."
    if os.path.isabs(raw) or (len(raw) > 1 and raw[1] == ":"):
        return None, "只收相对路径（如 db.py），不收绝对路径"
    exts = tuple(code_exts)
    if not raw.lower().endswith(exts):
        return None, "只能读源码/模板/文档：" + " ".join(exts)

    roots = tuple(code_roots)
    base = os.path.abspath(plugin_base_dir)
    plugins_root = os.path.dirname(base)
    cur_name = os.path.basename(base)

    cands = []
    if raw.split("/")[0] in roots:
        cands.append(os.path.join(plugins_root, raw))
    else:
        cands.append(os.path.join(base, raw))

    for cand in cands:
        real = os.path.realpath(cand)
        ok = any(
            os.path.commonpath([real, os.path.realpath(os.path.join(plugins_root, r))])
            == os.path.realpath(os.path.join(plugins_root, r))
            for r in roots
            if os.path.isdir(os.path.join(plugins_root, r))
        )
        if not ok:
            continue
        if os.path.isfile(real):
            return real, ""
    return None, f"没找到「{raw}」（只在 {cur_name} 和另外两个赛尔插件里找）"


def read_code_file(
    path: str,
    plugin_base_dir: str,
    *,
    pattern: str = "",
    start: int = 0,
    limit: int = 200,
    code_roots: Iterable[str] = CODE_ROOTS,
    code_exts: Iterable[str] = CODE_EXTS,
) -> str:
    """读取白名单源码文件，支持关键词搜索（命中 def/class 返回整块）与行号翻页。"""
    real, err = resolve_code_path(
        path, plugin_base_dir, code_roots=code_roots, code_exts=code_exts
    )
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
        with io.open(real, encoding="utf-8", errors="replace") as fh:
            lines = fh.read().split("\n")
    except OSError as exc:
        return f"读不了 {path}：{exc}"

    total = len(lines)
    rel_show = os.path.relpath(real, os.path.dirname(os.path.dirname(real)))

    if pattern:
        kw = str(pattern).strip()
        hits = [(i, ln) for i, ln in enumerate(lines) if kw in ln]
        if not hits:
            return (
                f"「{kw}」在 {rel_show}（共 {total} 行）里一处都没命中。\n"
                f"  试试更短的关键词，或者用 seer_read_code 的 start/limit 直接读某段。"
            )

        def _block(start_i: int) -> tuple[int, int]:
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
            while end > start_i + 1 and not lines[end - 1].strip():
                end -= 1
            return top, end

        def_re = re.compile(r"^\s*(async\s+)?(def|class)\s")
        for i, ln in hits:
            if def_re.match(ln):
                a, b = _block(i)
                ln_cnt = b - a
                body = "\n".join(
                    f"  {a + k + 1:>5}: {lines[a + k].rstrip()[:160]}"
                    for k in range(ln_cnt)
                )
                more = ""
                if len(hits) > 1:
                    others = "、".join(f"L{j + 1}" for j, _ in hits if j != i)[:100]
                    more = f"\n  （另外还命中 {len(hits) - 1} 处：{others}）"
                return (
                    f"{rel_show}　「{kw}」命中的定义（L{a + 1}~L{b}，共 {ln_cnt} 行）："
                    f"\n{body}{more}"
                )

        show = hits[:n]
        out_lines: list[str] = []
        last = -9
        marks = {i for i, _ in show}
        for i, _ in show:
            lo, hi = max(0, i - 2), min(len(lines), i + 3)
            if lo > last + 1:
                if out_lines:
                    out_lines.append("  " + "·" * 20)
                seg_start = lo
            else:
                seg_start = last + 1
            for k in range(seg_start, hi):
                mark = "→" if k in marks else " "
                out_lines.append(f"  {mark}{k + 1:>5}: {lines[k].rstrip()[:160]}")
            last = hi - 1
        tail = (
            f"\n  …… 还有 {len(hits) - len(show)} 处没显示"
            if len(hits) > len(show)
            else ""
        )
        return (
            f"{rel_show}　含「{kw}」的 {len(hits)} 处"
            f"（每处带前后 2 行上下文）：\n" + "\n".join(out_lines) + tail
        )

    seg = lines[off : off + n]
    if not seg:
        return f"{rel_show} 只有 {total} 行，从第 {off} 行开始没有内容了"
    body = "\n".join(
        f"  {off + i + 1:>5}: {ln.rstrip()[:160]}" for i, ln in enumerate(seg)
    )
    tail = (
        f"\n  …… 还有 {total - off - len(seg)} 行" if total > off + len(seg) else ""
    )
    return (
        f"{rel_show}　第 {off + 1}~{off + len(seg)} 行 / 共 {total} 行：\n"
        f"{body}{tail}"
    )


def find_callers(
    fname: str,
    plugin_base_dir: str,
    *,
    code_roots: Iterable[str] = CODE_ROOTS,
) -> str:
    """扫白名单赛尔插件源码，基于 AST 剔除 docstring 后定位 fname 全部调用点。"""
    name = str(fname or "").strip()
    if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", name):
        return f"「{name}」不像函数名（只能是字母/数字/下划线）"

    base = os.path.abspath(plugin_base_dir)
    plugins_root = os.path.dirname(base)

    call_re = re.compile(r"\b" + re.escape(name) + r"\s*\(")
    def_re = re.compile(r"^\s*(?:async\s+)?(?:def|class)\s+" + re.escape(name) + r"\b")
    any_def_re = re.compile(r"^\s*(?:async\s+)?def\s+(\w+)")

    hits: list[tuple[str, int, str, str]] = []
    scan_roots = [r for r in code_roots if os.path.isdir(os.path.join(plugins_root, r))]

    for root in scan_roots:
        pdir = os.path.join(plugins_root, root)
        for dirpath, _dirnames, filenames in os.walk(pdir):
            for fn in filenames:
                if not fn.endswith(".py"):
                    continue
                fp = os.path.join(dirpath, fn)
                try:
                    with io.open(fp, encoding="utf-8", errors="replace") as fh:
                        lines = fh.read().split("\n")
                except OSError:
                    continue
                in_doc: list[bool] = [False] * len(lines)
                try:
                    tree = ast.parse("\n".join(lines))
                    for node in ast.walk(tree):
                        if not isinstance(
                            node,
                            (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef),
                        ):
                            continue
                        body_nodes = getattr(node, "body", None) or []
                        if not body_nodes:
                            continue
                        first = body_nodes[0]
                        if not (
                            isinstance(first, ast.Expr)
                            and isinstance(getattr(first, "value", None), ast.Constant)
                            and isinstance(first.value.value, str)
                        ):
                            continue
                        lo = getattr(first, "lineno", 0)
                        hi = getattr(first, "end_lineno", lo)
                        for k in range(lo - 1, min(hi, len(lines))):
                            in_doc[k] = True
                except (SyntaxError, ValueError):
                    in_doc = [False] * len(lines)

                for i, ln in enumerate(lines):
                    if not call_re.search(ln):
                        continue
                    st = ln.strip()
                    if st.startswith("#") or in_doc[i] or def_re.match(ln):
                        continue
                    owner = "<模块顶层>"
                    ind0 = len(ln) - len(ln.lstrip())
                    for k in range(i - 1, -1, -1):
                        prev = lines[k]
                        if not prev.strip():
                            continue
                        m2 = any_def_re.match(prev)
                        if m2:
                            ind2 = len(prev) - len(prev.lstrip())
                            if ind2 < ind0:
                                owner = m2.group(1)
                                break
                    rel = os.path.relpath(fp, plugins_root).replace("\\", "/")
                    hits.append((rel, i + 1, owner, st))

    if not hits:
        return (
            f"「{name}」在三个赛尔插件里没有被调用（可能是死代码，"
            f"或者名字拼错了）。\n  想确认它存不存在，用 pattern={name} 查定义。"
        )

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


def write_dev_reply_file(base_dir: str, text: str) -> tuple[bool, dict]:
    """将 bot 测试结论原子写入 `_dev_reply.md`（上限 4000 字），返回 (ok, info)。"""
    body = str(text or "").strip()
    if not body:
        return False, {"error": "什么也没写。把测试结论写进来，比如「✅ 三件套对比 全过」这种一行一条。"}
    if len(body) > 4000:
        body = body[:4000] + "\n\n……（超 4000 字已截断，下次精简点）"
    if not base_dir:
        return False, {"error": "找不到数据目录，写不了反馈。"}

    path = os.path.join(base_dir, "_dev_reply.md")
    now = _dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    content = (
        f"# bot 的测试反馈\n\n"
        f"> 写入时间：{now}\n"
        f"> （每次覆盖，历史在 git）\n\n"
        f"---\n\n{body}\n"
    )
    try:
        tmp = path + ".tmp"
        with io.open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
        os.replace(tmp, path)
    except OSError as exc:
        return False, {"error": f"写反馈失败：{exc}（磁盘满了？或者目录只读）"}

    non_empty = [ln for ln in body.split("\n") if ln.strip()]
    brief = "\n".join(non_empty[:6])[:400]
    return True, {
        "path": path,
        "now": now,
        "chars": len(body),
        "lines": len(non_empty),
        "brief": brief,
    }
