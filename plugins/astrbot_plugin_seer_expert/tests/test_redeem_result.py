# -*- coding: utf-8 -*-
"""兑换回执的判定回归 —— 2026-11-28 06:22「皮肤换到了，bot 却说失败」。

**根因不是协议，是代码没照文档做**：`_xm/redeem.py` 文档第 23-28 行早就写死

    判成功只看 4549（获得物品包）；**300 只是通用提示，不能拿它当失败判据** ——
    成功那两次里有一次也带回 8015[0,300]

而 `seer_redeem.do_redeem` 里写的是 `if r.get("tip") is not None: 返回"码无效/已用过"`。
于是鱼片的皮肤码**实际到账了**，bot 却报「❌ 兑换失败：码无效 / 已用过」。

这里钉的是**话术方向**（协议没法在单测里联网跑）：
    300 + 没收到 4549 → 只能说「不确定，请上号确认」，不许断言失败
"""
from __future__ import annotations

import pytest

from seer_redeem import format_redeem_result

#: `_fmt_items` 查不到物品名时会退回「未知物品（id=…）」，单测够用
#: ★ 但光给个不存在的路径**不够**（2026-12-12 实测红的）：`_seerapi_db` 还有一条
#:   `ASTRBOT_INSTANCE` 兜底候选，跑测试的机器只要设了这个环境变量（交接/验证命令
#:   里就要设），`/nonexistent` 照样能命中实例里的真库 → id 被翻成「苍魂之魄」，
#:   `"40817" in msg` 就失败。所以下面用 `_no_db` 显式把库函数钉成 None，
#:   让「查不到库」这个前提真的成立 —— 断言本身一个字没动。
NODIR = "/nonexistent"


@pytest.fixture
def _no_db(monkeypatch):
    """让「查不到库」这个前提真的成立：验「拿不到名字时退回 id」那条路径。

    ★ 要掐**两层**兜底（2026-12-12 实测）：
      ① `seer_redeem._seerapi_db` → 找不到库返回 None；
      ② 但 `resolve_names(db=None)` 收到 None 之后**自己还会再找一遍**
         （`ASTRBOT_INSTANCE` → `dist/data`），跑测试的机器只要设了实例变量，
         照样能翻出「苍魂之魄」。
      所以第二层直接把 `resolve_names` 钉成空字典才是「查不到名字」的干净前提。
    """
    import seer_redeem
    monkeypatch.setattr(seer_redeem, "_seerapi_db", lambda *a, **k: None)
    monkeypatch.setattr(seer_redeem._xm_redeem(), "resolve_names", lambda *a, **k: {})


def _r(**kw):
    base = {"ok": False, "items": [], "item_ids": [], "codes": [], "tip": None, "note": ""}
    base.update(kw)
    return base


class TestRedeemResult:
    def test_有获得物品包就是成功(self, _no_db):
        r = _r(ok=True, item_ids=[(40817, 1)], codes=[43267, 4549])
        msg = format_redeem_result(r, 123456789, NODIR)
        assert "兑换成功" in msg
        assert "40817" in msg

    def test_只收到提示300不能判失败(self):
        """★ 本次真 bug 的回归：300 出现时绝不能断言失败。"""
        r = _r(codes=[43267, 8015], tip=300)
        msg = format_redeem_result(r, 123456789, NODIR)
        # ★ 别用 `"兑换失败" not in msg` —— 话术里那句「不代表**兑换失败**」自己会被命中，
        #   一开始就这么写，红的不是代码是断言（2026-11-28 自己踩的）
        assert not msg.startswith("❌"), f"又拿 300 判失败了：{msg[:40]}"
        assert "码无效" not in msg
        assert "不代表兑换失败" in msg
        assert "上号" in msg, "必须让本人上号确认，别替他把结论下了"

    def test_提示码0按成功引导(self):
        r = _r(codes=[43267, 8015], tip=0)
        msg = format_redeem_result(r, 1, NODIR)
        assert "提示码 0" in msg
        assert "到账" in msg

    def test_连包都没回才说没受理(self):
        r = _r()
        msg = format_redeem_result(r, 1, NODIR)
        assert "没有回应" in msg
        assert "上号" not in msg, "连包都没回就别说「可能已到账」"

    def test_回话里带收到过的命令号(self):
        """出问题时得能跟日志对上，命令号要露出来。"""
        r = _r(codes=[43267, 8015], tip=300)
        msg = format_redeem_result(r, 1, NODIR)
        assert "8015" in msg or "43267" in msg


class TestTrace:
    """兑换记录的落盘与读取 —— 2026-11-28 鱼片提的「不然又像皮肤那样没地方查」。"""

    REC = {"ok": True, "tip": 300, "codes": [43267, 4549, 8015],
           "items": [0, 0, 1795819246, 4760, 0, 0, 0, 0],
           "item_ids": [], "note": "兑换成功"}

    def test_存取往返且原始包不丢(self, tmp_path):
        from seer_redeem import append_trace, recent_traces
        append_trace(tmp_path, mmid=123456789, code="DEMO1234567890AB",
                     result=self.REC, reply="✅ x\n· **获得精灵**「嗒啦啦」（id=4760）")
        recs = recent_traces(tmp_path)
        assert len(recs) == 1
        assert recs[0]["raw"] == self.REC["items"], "原始包没存下来 —— 那就白做了"
        assert recs[0]["tip"] == 300

    def test_按号过滤(self, tmp_path):
        from seer_redeem import append_trace, recent_traces
        append_trace(tmp_path, mmid=1, code="AAA", result=self.REC, reply="x")
        append_trace(tmp_path, mmid=2, code="BBB", result=self.REC, reply="y")
        assert [r["mmid"] for r in recent_traces(tmp_path, mmid=2)] == ["2"]
        assert len(recent_traces(tmp_path, mmids=[1, 2])) == 2

    def test_滚动只留最近若干条(self, tmp_path):
        from seer_redeem import TRACE_KEEP, append_trace, recent_traces
        for i in range(TRACE_KEEP + 5):
            append_trace(tmp_path, mmid=1, code=f"C{i}", result=self.REC, reply="x")
        assert len(recent_traces(tmp_path, limit=999)) == TRACE_KEEP

    def test_回话里码要掩码且不念技术行(self):
        from seer_redeem import format_traces
        recs = [{"ts": "2026-11-28 06:40", "mmid": "123456789", "ok": True, "tip": 300,
                 "code": "DEMO1234567890AB",
                 "reply": ("✅ a\n· **获得精灵**「嗒啦啦」（id=4760）\n"
                           "· 服务端提示码 **300**｜收到的命令 [43267, 8015]")}]
        s = format_traces(recs)
        assert "DEMO…AB" in s, f"码没掩码：{s}"
        assert "DEMO1234567890AB" not in s
        assert "服务端提示码" not in s, "技术行不该念给群友"
        assert "嗒啦啦" in s


class TestPetGrant:
    """「获得精灵」的 4549 —— 2026-11-28 首次抓到实测样本（鱼片的嗒啦啦码）。

    body 形状和物品包**完全不同**：`[0, 0, 时间戳, 精灵id, 0...]`，没有"数量"这一项，
    所以 `(id, qty)` 那套扫描永远抠不出来。
    """

    BODY = [0, 0, 1795819246, 4760, 0, 0, 0, 0]      # 4760 = 嗒啦啦

    def test_真实精灵包能认出来(self, data_dir):
        from seer_redeem import _fmt_items, _pick_pet_grant
        dd = data_dir / "astrbot_plugin_seer_expert"
        assert _pick_pet_grant(self.BODY, dd) == 4760, "精灵包没认出来"
        lines = _fmt_items([], dd, raw=self.BODY)
        assert lines and "获得精灵" in lines[0], f"话术不对：{lines}"
        assert "嗒啦啦" in lines[0], f"没翻出精灵名：{lines}"

    def test_物品包不会被当成精灵(self, data_dir):
        from seer_redeem import _pick_pet_grant
        dd = data_dir / "astrbot_plugin_seer_expert"
        assert _pick_pet_grant([0, 2, 300066, 1, 300917, 1, 0, 0, 0, 0, 0, 0], dd) is None
        assert _pick_pet_grant([0, 0, 0, 0, 1, 40817, 1, 0, 0, 0], dd) is None


class TestSeerapiPath:
    """`_seerapi_db` 的路径推断 —— 2026-11-28 真机暴露：所有物品显示「未知物品」。"""

    def test_data_dir传plugin_data根也能找到库(self, data_dir):
        """★ `do_redeem` 传的是 **plugin_data 根**（`redeem.db` 也在根下）。

        原来只按「插件子目录」推 `d.parent/兄弟插件/seerapi.sqlite`，
        根传进来就推成 `core/data/astrbot_plugin_seer_info/…` → 不存在 →
        `resolve_names` 拿空字典 → 每个物品都是「未知物品（id=…）」。
        """
        from seer_redeem import _fmt_items, _xm_redeem
        body = [0, 2, 300135, 3, 300785, 3, 0, 0, 0, 0, 0, 0]   # 实测那次的两个珠子
        lines = _fmt_items(_xm_redeem()._pick_items(body), data_dir, raw=body)
        assert lines, "没输出"
        assert "未知物品" not in lines[0], f"根路径下查不到库：{lines}"
        assert any("能量珠" in x for x in lines), f"名字不对：{lines}"

    def test_data_dir传插件子目录也能找到库(self, data_dir):
        """老的调用方式（传插件自己的 plugin_data 子目录）不能坏。"""
        from seer_redeem import _fmt_items, _xm_redeem
        body = [0, 0, 0, 0, 1, 40817, 1, 0, 0, 0]
        lines = _fmt_items(_xm_redeem()._pick_items(body),
                           data_dir / "astrbot_plugin_seer_expert", raw=body)
        assert lines and "苍魂之魄" in lines[0], f"子目录形态坏了：{lines}"


class TestProtoReload:
    """`_xm/redeem.py` 的加载缓存 —— 2026-11-28「光重载插件不行吗」挖出来的。

    框架重载插件时按 `data.plugins.<插件>.*` 前缀清 sys.modules，
    而原实现走的 `import_module("redeem")` 是**裸名**，清不到 →
    改 `_xm/redeem.py` 必须整进程重启。改成按 mtime 缓存后，重载就能生效。
    """

    def test_同mtime复用同一对象(self):
        from seer_redeem import _xm_redeem
        a = _xm_redeem()
        b = _xm_redeem()
        assert a is b, "同样的文件不该每次重新 exec（那是性能坑）"

    def test_文件变了会重新加载(self):
        """mtime 一变就重新 exec —— 这是「重载插件即生效」的关键。

        ★ 一开始想用 `SEER_XM_DIR` 指到临时目录来验，跑出来发现模块路径还是真文件：
          `seer_pvp._XM` 是**模块导入时**算好的（`_XM = _find_xm()` 在模块级），
          运行中改环境变量没用。所以这里直接动缓存里的 mtime 来验语义。
        """
        import seer_redeem
        a = seer_redeem._xm_redeem()
        seer_redeem._XM_MOD["mtime"] = 0.0          # 模拟「文件被改过」
        b = seer_redeem._xm_redeem()
        assert b is not a, "mtime 变了应重新加载 —— 不然改完还得重启"


class TestSkinFallback:
    """皮肤 id 的翻译 —— 2026-11-28 加（皮肤兑换码给的是 `pet_skin.id`，不是物品 id）。

    依赖真实 seerapi.sqlite；没有库的机器上 `data_dir` fixture 会自己 skip。
    """

    def _fmt(self, data_dir, pairs):
        from seer_redeem import _fmt_items
        # `_seerapi_db` 拿 data_dir 的**父目录**去找兄弟插件，所以这里要指到本插件的 plugin_data 子目录
        return _fmt_items(pairs, data_dir / "astrbot_plugin_seer_expert")

    def test_皮肤id能翻成名字(self, data_dir):
        lines = self._fmt(data_dir, [(500, 1)])
        assert lines, "没输出"
        assert "皮肤" in lines[0], f"皮肤没被识别：{lines[0]}"
        assert "未知物品" not in lines[0]

    def test_撞号时物品优先(self, data_dir):
        """id=1 在 item（赛尔豆）和 pet_skin（漆墨白羽·米瑞斯）里都有 → 必须取物品，别翻成皮肤。"""
        lines = self._fmt(data_dir, [(1, 1)])
        assert lines
        assert "皮肤" not in lines[0], f"撞号时翻成了皮肤：{lines[0]}"

    def test_刻印仍然优先于皮肤(self, data_dir):
        lines = self._fmt(data_dir, [(40817, 1)])      # 苍魂之魄
        assert lines and "苍魂之魄" in lines[0]

    def test_大id扫描行为没变(self):
        """`_pick_items` 保持原样：≥1000 的才扫，两个已实测样本都要对上。"""
        from seer_redeem import _xm_redeem
        R = _xm_redeem()
        assert R._pick_items([0, 2, 300066, 1, 300917, 1, 0, 0, 0, 0, 0, 0]) == \
            [(300066, 1), (300917, 1)]
        assert R._pick_items([0, 0, 0, 0, 1, 40817, 1, 0, 0, 0]) == [(40817, 1)]

    def test_小id靠库里反查捞出来(self, data_dir):
        """皮肤 id=500（<1000，_pick_items 扫不到）要能从原始 body 里被认出来。"""
        from seer_redeem import _pick_small_ids
        u = [0, 0, 0, 0, 1, 500, 1, 0, 0, 0]      # 500 = 皮肤「溃朽之心·谧娜」
        got = _pick_small_ids(u, data_dir / "astrbot_plugin_seer_expert")
        ids = [i for i, _q in got]
        assert 500 in ids, f"没认出 500：{got}"

    def test_嗒啦啦皮肤能认出来(self, data_dir):
        """真实用例（2026-11-28 鱼片换到的）：`pet_skin.id=841` = 闪耀探险家·嗒啦啦。

        这条同时钉住两件事：
          · `_pick_items` 的 ≥1000 下限会把它过滤掉（皮肤 id 才 841）
          · 镜像消歧：(1,841) 和 (841,1) 都命中库里（1=赛尔豆），必须只留 (841,1)
        """
        from seer_redeem import _fmt_items, _pick_small_ids
        dd = data_dir / "astrbot_plugin_seer_expert"
        body = [0, 0, 0, 0, 1, 841, 1, 0, 0, 0]
        got = _pick_small_ids(body, dd)
        assert got == [(841, 1)], f"镜像没消歧或没认出来：{got}"
        lines = _fmt_items([], dd, raw=body)
        assert lines and "闪耀探险家" in lines[0], f"没翻出皮肤名：{lines}"
        # 还要带上「挂在哪只精灵上」—— 用户一眼能对（截图里就是 嗒啦啦）
        assert "嗒啦啦" in lines[0], f"没带精灵名：{lines[0]}"

    def test_库里没有的小id不瞎认(self, data_dir):
        """反查的意义就在这：库里没有的数字不能硬猜成物品。"""
        from seer_redeem import _pick_small_ids
        got = _pick_small_ids([0, 0, 0, 0, 1, 999, 1, 0, 0, 0],
                              data_dir / "astrbot_plugin_seer_expert")
        ids = [i for i, _q in got]
        # 999 若库里真没有就不该出现；若恰好有（物品/皮肤/精灵），那也必须能查到名字
        if ids:
            from seer_redeem import _seerapi_db, _xm_redeem
            names = _xm_redeem().resolve_names(
                ids, _seerapi_db(data_dir / "astrbot_plugin_seer_expert"))
            assert all(i in names for i in ids), f"认出了库里没有的 id：{ids}"

    def test_道具和皮肤混装两条都要报(self, data_dir):
        """★ 2026-11-28 鱼片问「一个码里多种东西能不能检测」时翻出的坑。

        原来写的是 `if not item_ids and raw:` —— 只在**一个都没抠到**时才去捞小 id。
        道具（id≥1000）抠到了，皮肤（id<1000）那条就被整段吞掉。现在两条路合并。
        """
        from seer_redeem import _fmt_items, _xm_redeem
        dd = data_dir / "astrbot_plugin_seer_expert"
        body = [0, 2, 300066, 1, 841, 1, 0, 0, 0, 0]      # 水晶 + 皮肤
        lines = _fmt_items(_xm_redeem()._pick_items(body), dd, raw=body)
        assert len(lines) == 2, f"混装漏了一条：{lines}"
        assert any("通用刻印激活水晶" in x for x in lines)
        assert any("闪耀探险家" in x for x in lines)

    def test_道具刻印皮肤三合一(self, data_dir):
        """三种混装都要出来，别只认前两种。"""
        from seer_redeem import _fmt_items, _xm_redeem
        dd = data_dir / "astrbot_plugin_seer_expert"
        body = [0, 3, 300066, 2, 40817, 1, 841, 1, 0, 0]
        lines = _fmt_items(_xm_redeem()._pick_items(body), dd, raw=body)
        assert len(lines) == 3, f"三合一只出来 {len(lines)} 条：{lines}"
        assert any("水晶" in x for x in lines)
        assert any("苍魂之魄" in x for x in lines)
        assert any("闪耀探险家" in x for x in lines)


def test_self_service_account_skips_online_self_check_and_formats_clearly(tmp_path, monkeypatch):
    """目标号 == 插件服务小号时：
    1. seer_online.format_online 明确提示该号是 Bot 自己的服务小号（不常驻、不顶真人）；
    2. seer_redeem.do_redeem 跳过自查在线（否则自己登录查自己永远返回 online=True）。
    """
    import asyncio
    import types

    import seer_online as O
    import seer_redeem as R

    prof = O.UserProfile(user_id=11223344, online=True, server_id=5, is_self_service_account=True)
    txt = O.format_online(prof)
    assert "服务小号" in txt and "不会顶掉真人" in txt

    # Mock get_bind + query_online_async（若被误调则抛错）+ _xm_redeem
    monkeypatch.setattr(R, "get_bind", lambda _dd, _qq, _mmid=None: (11223344, "dummy_pw"))
    called_online = []

    async def _boom_online(*a, **kw):
        called_online.append((a, kw))
        return O.UserProfile(user_id=11223344, online=True)

    monkeypatch.setattr(O, "query_online_async", _boom_online)
    fake_xm = types.SimpleNamespace(
        redeem=lambda mmid, pwd, code, timeout=8.0: {
            "ok": True,
            "items": [],
            "item_ids": [],
            "codes": [4549],
            "tip": 0,
            "note": "",
        }
    )
    monkeypatch.setattr(R, "_xm_redeem", lambda: fake_xm)

    res = asyncio.run(
        R.do_redeem(
            tmp_path,
            "10001",
            "TESTCODE123",
            account="11223344",
            password="dummy_svc_pw",
            io_lock=asyncio.Lock(),
        )
    )
    assert called_online == [], "目标号等于服务小号时不应自查在线"
    assert "兑换成功" in res

