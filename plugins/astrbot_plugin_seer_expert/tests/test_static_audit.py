# -*- coding: utf-8 -*-
"""静态审计：把 `_re/audit_seer.py` 的四项检查纳入 pytest。

① self.kb.X() / k.X() 调用了 db.py 里不存在的方法
② hasattr(self, "X") 守卫 —— X 真不存在时静默返回默认值（type_name_of 那类坑）
③ @llm_tool / @command 名字重复注册
④ 工作区 vs 运行版是否一致

检查逻辑复用 `_re/audit_seer.py`，不复制一份，避免两边慢慢漂移。
CLI 入口照旧：`python _re/audit_seer.py`
"""
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
AUDIT_PATH = ROOT / "_re" / "audit_seer.py"

# (相对路径, 展示名)
TARGETS = [
    ("astrbot_plugin_seer_expert/main.py", "expert/main.py"),
    ("seer-cli/seer.py", "seer-cli/seer.py"),
    ("astrbot_plugin_seer_dsh/main.py", "dsh/main.py"),
    ("astrbot_plugin_seer_info/main.py", "info/main.py"),
    ("astrbot_plugin_seer_info/service.py", "info/service.py"),
]


@pytest.fixture(scope="module")
def audit():
    if not AUDIT_PATH.is_file():
        pytest.skip(f"找不到 {AUDIT_PATH}")
    spec = importlib.util.spec_from_file_location("audit_seer", AUDIT_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def kb_ok(audit):
    return audit.kb_members()


def _path(rel: str) -> Path:
    p = ROOT / rel
    if not p.is_file():
        pytest.skip(f"{rel} 不存在")
    return p


# ── ① 未定义方法 ─────────────────────────────────────────────────────────
@pytest.mark.parametrize("rel,label", TARGETS)
def test_no_undefined_kb_calls(audit, kb_ok, rel, label):
    issues = audit.check_kb_calls(str(_path(rel)), kb_ok, label)
    assert not issues, "调用了 db.py 不存在的方法：\n" + "\n".join(
        f"  L{line}  {msg}" for _, line, msg in issues
    )


# ── ② hasattr 守卫陷阱 ───────────────────────────────────────────────────
@pytest.mark.parametrize("rel,label", TARGETS)
def test_no_hasattr_traps(audit, rel, label):
    issues = audit.hasattr_guards(str(_path(rel)), label)
    assert not issues, "hasattr 守着一个不存在的属性（会静默返回默认值）：\n" + "\n".join(
        f"  L{line}  hasattr(self, {name!r})" for _, line, name in issues
    )


# ── ③ 工具名重复 & 跨插件命令撞车 ────────────────────────────────────────
@pytest.mark.parametrize("rel,label", TARGETS)
def test_no_duplicate_tools(audit, rel, label):
    issues = audit.dup_tools(str(_path(rel)), label)
    assert not issues, "工具/命令名重复注册：\n" + "\n".join(
        f"  L{line}  {msg}" for _, line, msg in issues
    )


def test_no_cross_plugin_command_collisions(audit):
    """expert 与 info 之间绝不允许注册相同的主命令名或别名。"""
    issues = audit.cross_plugin_command_collisions()
    assert not issues, "双插件存在命令撞车：\n" + "\n".join(
        f"  L{line}  {msg}" for _, line, msg in issues
    )


# ── ④ 工作区 vs 运行版 ───────────────────────────────────────────────────
def test_workspace_matches_runtime(audit):
    """运行版目录不存在时（换机器 / 没装 AstrBot）自动跳过。"""
    run_root = Path(audit.RUN)
    if not run_root.is_dir():
        pytest.skip(f"运行版目录不存在：{run_root}")

    diffs = []
    for plugin in (audit.EXPERT, audit.INFO, audit.DSH):
        ws, rs = Path(audit.WORK) / plugin, run_root / plugin
        if not ws.is_dir() or not rs.is_dir():
            continue
        for p1 in ws.rglob("*.py"):
            if "__pycache__" in p1.parts or "tests" in p1.parts:
                continue
            rel = p1.relative_to(ws)
            p2 = rs / rel
            if not p2.is_file():
                diffs.append(f"{plugin}/{rel} 运行版缺失")
            elif p1.read_bytes() != p2.read_bytes():
                diffs.append(f"{plugin}/{rel} 内容不同")

    assert not diffs, "工作区和运行版没同步：\n" + "\n".join(f"  {d}" for d in diffs)


# ── ⑤ 模块级未定义变量/漏导入守卫（防 NameError: asyncio 等回归）──────────
def test_no_undefined_module_names():
    import ast
    import builtins

    plugin_dir = Path(__file__).resolve().parents[1]
    builtin_names = set(dir(builtins)) | {
        "__file__", "__name__", "__doc__", "__package__", "__spec__", "__all__", "__annotations__"
    }
    bad = []
    for p in sorted(plugin_dir.rglob("*.py")):
        if any(part in p.parts for part in ("__pycache__", ".pytest_cache", "_xm", "tests")):
            continue
        tree = ast.parse(p.read_text(encoding="utf-8"), str(p))
        if any(isinstance(n, ast.ImportFrom) and any(a.name == "*" for a in n.names) for n in ast.walk(tree)):
            continue
        defined = set(builtin_names)
        ann_nodes = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                defined.add(node.name)
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if node.returns:
                        ann_nodes.update(id(s) for s in ast.walk(node.returns))
                    for a in (node.args.posonlyargs + node.args.args + node.args.kwonlyargs
                              + ([node.args.vararg] if node.args.vararg else [])
                              + ([node.args.kwarg] if node.args.kwarg else [])):
                        defined.add(a.arg)
                        if a.annotation:
                            ann_nodes.update(id(s) for s in ast.walk(a.annotation))
            elif isinstance(node, ast.AnnAssign) and node.annotation:
                ann_nodes.update(id(s) for s in ast.walk(node.annotation))
            elif isinstance(node, ast.Import):
                for a in node.names:
                    defined.add((a.asname or a.name).split(".")[0])
            elif isinstance(node, ast.ImportFrom):
                for a in node.names:
                    if a.name != "*":
                        defined.add(a.asname or a.name)
            elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
                defined.add(node.id)
            elif isinstance(node, ast.ExceptHandler) and node.name:
                defined.add(node.name)
            elif isinstance(node, ast.alias):
                defined.add((node.asname or node.name).split(".")[0])
            elif isinstance(node, ast.arg):
                defined.add(node.arg)
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                if id(node) not in ann_nodes and node.id not in defined:
                    bad.append(f"{p.relative_to(plugin_dir)}:{node.lineno} 未定义 `{node.id}`")
    assert not bad, "发现疑似漏导入/未定义名称：\n" + "\n".join(bad)
