# -*- coding: utf-8 -*-
"""`pet_users` 的回退路径：**carry 里没有 ≠ 这只精灵没被人带过**。

来由（2026-12-02 二十二号鱼，鱼片转的群友反馈）：

群友带帕拉莫(3974)这只野怪整活打了几局，问 bot「这只谁在玩」，bot 回「没有数据」。
查库发现：

```
carry   : monster_id=3974 → 0 行
matches : 1 批 / 1 号(333333333) / 1 场 / attr=unknown / lineup 里有 3974
```

原因是 `arena_monitor.attribution()` 的**保守口径**：前后两批快照的阵容或套装只要变了
就判 unknown（"不知道那几场用的是哪套 12 只，不猜"），而 carry 只收归因成功的局
（`attr == "unknown"` 时 `continue`）。于是「临时换一只进来打几局再换回来」这种整活，
**注定一条都进不了 carry** —— 用户明明做了，工具说没有。

修法：carry 为空时回退查 `matches.lineup`（`json_each` 精确匹配 id，不用 LIKE 免得
3974 命中 13974），把「带了但归因不到」与「真没人带」区分开。
"""
import json
import sqlite3
import time

import seer_arena_view as V

PET = 3974
UID = 333333333
LINEUP = [4004, 3432, 3311, 3541, 4766, 4186, 3425, 4364, 3788, PET, 4147, 4950]


def _make_db(tmp_path, *, with_carry: bool, with_matches: bool, lineup=None) -> str:
    """造一个最小 arena.db：只需要 carry / matches 两张表的相关列。"""
    lineup = LINEUP if lineup is None else lineup
    db = tmp_path / "arena.db"
    con = sqlite3.connect(db)
    con.executescript("""
        create table carry(uid integer, ts integer, suit_id integer, suit_name text,
                           monster_id integer, matches integer, wins integer, rank integer,
                           attr text, draws integer default 0);
        create table matches(id integer primary key autoincrement, uid integer not null,
                             ts integer not null, season integer, n_match integer, n_win integer,
                             kind text, suit_id integer, suit_name text, lineup text, attr text);
    """)
    now = int(time.time())
    if with_matches:
        con.execute(
            "insert into matches(uid, ts, season, n_match, n_win, kind, suit_id, suit_name,"
            " lineup, attr) values(?,?,?,?,?,?,?,?,?,?)",
            (UID, now - 3600, 4, 1, 1, "normal", 447, "晨曦之星战甲",
             json.dumps(lineup, ensure_ascii=False), "unknown"))
    if with_carry:
        for pid in lineup:
            con.execute(
                "insert into carry(uid, ts, suit_id, suit_name, monster_id, matches, wins,"
                " rank, attr, draws) values(?,?,?,?,?,?,?,?,?,?)",
                (UID, now - 3600, 447, "晨曦之星战甲", pid, 1, 1, 39, "exact", 0))
    con.commit()
    con.close()
    return str(tmp_path)


def test_carry_empty_but_lineup_mentions_falls_back(tmp_path):
    """carry 0 行、matches 有它 → 要回「被带过」，不能回空。"""
    data = V.pet_users(_make_db(tmp_path, with_carry=False, with_matches=True), PET, 30)
    assert data["players"] == []
    assert data["lineup_only"] is True
    assert data["lineup_uids"] == 1
    assert data["lineup_batches"] == 1
    assert data["lineup_matches"] == 1
    ex = data["lineup_example"]
    assert ex["uid"] == UID
    assert [x["id"] for x in ex["lineup"]] == LINEUP
    assert len(ex["lineup"]) == 12


def test_carry_present_keeps_old_shape(tmp_path):
    """有 carry 时行为不变（不加 lineup_only，走原来的 players/best 结构）。"""
    data = V.pet_users(_make_db(tmp_path, with_carry=True, with_matches=True), PET, 30)
    assert data["player_count"] == 1
    assert data["total_matches"] == 1
    assert "lineup_only" not in data


def test_nothing_anywhere_stays_empty(tmp_path):
    """库里完全没这只 → 仍是空结果，不能被回退逻辑伪造出命中。"""
    data = V.pet_users(_make_db(tmp_path, with_carry=False, with_matches=False), PET, 30)
    assert data["players"] == []
    assert data["player_count"] == 0
    assert "lineup_only" not in data
    assert data.get("best") is None


def test_prefix_id_does_not_match(tmp_path):
    """json_each 精确匹配：13974 不能因为 3974 是它的子串被算进来。"""
    # 刻意造一套「含 13974、不含 3974」的阵容（别拿 LINEUP 切片 —— 里面本来就有 3974）
    other = [13974, 4004, 3432, 3311, 3541, 4766, 4186, 3425, 4364, 3788, 4147, 4950]
    data = V.pet_users(_make_db(tmp_path, with_carry=False, with_matches=True, lineup=other),
                       PET, 30)
    assert data["players"] == []
    assert "lineup_only" not in data, "3974 不在阵容里（只有 13974），不该命中"


def test_multiple_uids_all_listed(tmp_path):
    """「好几个人都带过」→ 每个号各取最近一批，不能只报一个号。

    来由（2026-12-02）：鱼片追问「帕拉莫就一局吗，我看群友意思是好几个人都带过」。
    只给全局最近一条，会被读成「就他一个人带过」。
    """
    db = tmp_path / "arena.db"
    con = sqlite3.connect(db)
    con.executescript("""
        create table carry(uid integer, ts integer, suit_id integer, suit_name text,
                           monster_id integer, matches integer, wins integer, rank integer,
                           attr text, draws integer default 0);
        create table matches(id integer primary key autoincrement, uid integer not null,
                             ts integer not null, season integer, n_match integer, n_win integer,
                             kind text, suit_id integer, suit_name text, lineup text, attr text);
    """)
    now = int(time.time())
    for i, (uid, n) in enumerate(((111111111, 1), (222222222, 2))):
        con.execute(
            "insert into matches(uid, ts, season, n_match, n_win, kind, suit_id, suit_name,"
            " lineup, attr) values(?,?,?,?,?,?,?,?,?,?)",
            (uid, now - 3600 * (i + 1), 4, n, n, "normal", 447, "晨曦之星战甲",
             json.dumps(LINEUP, ensure_ascii=False), "unknown"))
    con.commit()
    con.close()

    data = V.pet_users(str(tmp_path), PET, 30)
    assert data["lineup_uids"] == 2
    assert data["lineup_batches"] == 2
    assert data["lineup_matches"] == 3
    assert [x["uid"] for x in data["lineup_examples"]] == [111111111, 222222222], \
        "应按最近一批排序，且两人都在"
    assert data["lineup_example"]["uid"] == 111111111, "兼容字段 = 最近那一条"
