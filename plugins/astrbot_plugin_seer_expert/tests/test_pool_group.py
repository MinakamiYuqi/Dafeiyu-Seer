# -*- coding: utf-8 -*-
"""「竞技」到底指哪个池 —— 2026-12-12 修的口径分裂。

## 原来的 bug

同一句话在两个入口给出不同答案：

    /巅峰池 竞技（出图，走 render_pool_card.normalize_mode）  → arena = ban_0/ban_2/ban_3
    seer_pool(pool="竞技")（工具，走 db.pool_match）          → **cost_35**

因为 `pool_match` 的兜底是**模糊包含**：`"竞技" in label`，而 label 里带「竞技」
的只有 `cost_35` 的「**大师竞技点** 35 点」。ban_* 的 label 是「禁止池（限0）」这种，
一个都不带「竞技」二字，所以永远轮不到它们。

## 定的口径

**「竞技」= ban_0 / ban_2 / ban_3 三个池**（禁止池 / 限制池 / 准限制池），
和出图那边一致。「大师竞技点」是另一套按费用分的池（cost_*），不是「竞技」。

★ 为什么不把三档合成一个池：限0 / 限2 / 限3 是**不同处罚档**，
  玩家要的就是「这只被限几」，糊成一个大名单反而丢信息。

## 顺带

「大师」原来看运气（模糊命中 cost_0 = 0 费那一档），现在给全 5 档。
"""
from __future__ import annotations

import pytest


@pytest.fixture()
def pools(k):
    """真实 pvp.db 上的池列表；没有手册库的机器 skip。"""
    got = k.pool_list()
    if not got:
        pytest.skip("没有池子数据（manual_db/pvp.db 缺失）")
    return got


class TestPoolGroup:
    def test_竞技不再落到大师竞技点(self, k, pools):
        """★ 本次修的就是这条：模糊匹配把「竞技」命到了 cost_35。"""
        m = k.pool_match("竞技")
        # 允许还返回单个池（说明还没改），但绝不能是 cost_*
        if m:
            assert not str(m["key"]).startswith("cost_"), \
                f"「竞技」又落到大师竞技点了：{m['key']} / {m['label']}"

    def test_竞技是三个ban池(self, k, pools):
        grp = k.pool_group("竞技")
        keys = [p["key"] for p in grp]
        assert keys == ["ban_0", "ban_2", "ban_3"], f"「竞技」给的池不对：{keys}"
        for p in grp:
            assert p["pets"], f"{p['key']} 是空的 —— 数据没同步？"

    def test_竞技走pool_view是match_group(self, k, pools):
        v = k.pool_view(pool="竞技")
        assert v["mode"] == "match_group", f"mode 不对：{v['mode']}"
        assert [p["key"] for p in v["group"]] == ["ban_0", "ban_2", "ban_3"]
        assert v["empty_hint"] is None

    def test_大师给全五档(self, k, pools):
        grp = k.pool_group("大师")
        keys = [p["key"] for p in grp]
        assert keys == ["cost_0", "cost_6", "cost_10", "cost_20", "cost_35"], \
            f"「大师」给的档不对：{keys}"


class TestNoRegression:
    """成组解析**不许抢**原来那些精确说法 —— 这是最容易改坏的地方。"""

    def test_具体费用仍给单个池(self, k, pools):
        m = k.pool_match("35")
        assert m and m["key"] == "cost_35", f"「35」变成了 {m}"

    def test_限2仍是ban_2(self, k, pools):
        for word in ("限2", "限二"):
            m = k.pool_match(word)
            assert m and m["key"] == "ban_2", f"「{word}」变成了 {m}"

    def test_限0仍是ban_0(self, k, pools):
        m = k.pool_match("限0")
        assert m and m["key"] == "ban_0"

    def test_专家仍是专家池(self, k, pools):
        m = k.pool_match("专家")
        assert m and m["key"] == "expert_0"

    def test_组名不会吃掉限制这种模糊词(self, k, pools):
        """「限制」在 ban_2 的 label 里（限制池（限2）），不能被组抢走。"""
        assert k.pool_group("限制") == [], "「限制」不该当组名"
        m = k.pool_match("限制")
        assert m and m["key"] == "ban_2", f"「限制」变成 {m}"

    def test_认不出时提示里带组名(self, k, pools):
        """认不出来时得告诉模型「竞技 / 大师」也是合法说法，否则它自己去猜近义词。"""
        v = k.pool_view(pool="随便什么")
        assert v["mode"] == "match" and v["matched"] is None
        hint = v["empty_hint"] or ""
        assert "竞技" in hint and "大师" in hint, hint


class TestGroupText:
    """文字层 —— `seer_pool` 工具与 `/池子` 命令共用的那一份排版。"""

    def test_竞技排版分档列出(self, k, pools):
        from render_pool_card import format_pool_group
        txt = format_pool_group(k.pool_group("竞技"), "v-test")
        assert "【竞技限制池】" in txt, txt
        # 三档一个都不能少，而且**分档列**（不然丢「被限几」这个信息）
        for label in ("禁止池（限0）", "限制池（限2）", "准限制池（限3）"):
            assert label in txt, f"少了 {label}：{txt}"
        assert "限2" in txt and "限3" in txt
        assert "（数据版本 v-test）" in txt
        # 不该混进大师池的档
        assert "大师竞技点" not in txt

    def test_大师排版是五档(self, k, pools):
        from render_pool_card import format_pool_group
        txt = format_pool_group(k.pool_group("大师"), "")
        assert "【大师竞技点】" in txt
        for n in ("0", "6", "10", "20", "35"):
            assert f"大师竞技点 {n} 点" in txt, f"少了 {n} 费：{txt}"

    def test_空组不炸(self):
        from render_pool_card import format_pool_group
        assert format_pool_group([], "") == "没有池子数据。"

    def test_池子是空的时候标空而不是空白(self):
        """某档一只都没有时要说「（空）」，别留个光秃秃的冒号。"""
        from render_pool_card import format_pool_group
        txt = format_pool_group(
            [{"key": "ban_0", "label": "禁止池（限0）", "pets": [], "deadline": ""}], "")
        assert "（空）" in txt
