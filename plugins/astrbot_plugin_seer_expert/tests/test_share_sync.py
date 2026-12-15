# -*- coding: utf-8 -*-
"""share_sync：分享库的下载校验与读取。

守两件事：
  ① 下到的不能是 HTML 错误页（代理挂了 / 被墙时 GitHub 会回 200 的挑战页，
     直接落盘就是个假库，之后所有查询都报 "no such table" —— 比下载失败更难查）
  ② 口径不能被念错 —— share_pets.matches 是「所在阵容的累计场次」，不是出场次数
"""
import sqlite3

import share_sync as S

SCHEMA = """
create table share_daily(date text primary key, matches integer, wins integer, players integer);
create table share_suits(suit_name text primary key, matches integer, wins integer,
                         win_rate real, delta real);
create table share_pets(monster_id integer primary key, matches integer, wins integer,
                        win_rate real, delta real);
create table share_meta(key text primary key, value text);
"""


def _make_db(path, *, pets=(), suits=(), days=(), meta=None):
    con = sqlite3.connect(str(path))
    try:
        con.executescript(SCHEMA)
        con.executemany("insert into share_pets values (?,?,?,?,?)", pets)
        con.executemany("insert into share_suits values (?,?,?,?,?)", suits)
        con.executemany("insert into share_daily values (?,?,?,?)", days)
        con.executemany("insert into share_meta values (?,?)", meta or [])
        con.commit()
    finally:
        con.close()
    return path


# ------------------------------------------------------------ 下载侧防护

def test_looks_like_sqlite_rejects_html(tmp_path):
    """★ 200 + HTML 挑战页不能被当成库。"""
    html = tmp_path / "err.db"
    html.write_bytes(b"<!DOCTYPE html><html><body>404</body></html>")
    assert S._looks_like_sqlite(html) is False


def test_looks_like_sqlite_accepts_real_db(tmp_path):
    db = _make_db(tmp_path / "ok.db")
    assert S._looks_like_sqlite(db) is True


def test_looks_like_sqlite_on_missing_file(tmp_path):
    assert S._looks_like_sqlite(tmp_path / "nope.db") is False


def test_required_tables_are_the_four_exports(tmp_path):
    """四个表名跟 export_share.py 的 SCHEMA 对齐，改导出侧要同步改这里。"""
    db = _make_db(tmp_path / "ok.db")
    names = S._table_names(db)
    for t in S.REQUIRED_TABLES:
        assert t in names


# ------------------------------------------------------------ 读取侧

def test_read_meta_missing_db_returns_empty(tmp_path):
    """没装监控 / 没同步过 → 返回 {}，不许抛。"""
    assert S.read_meta(str(tmp_path)) == {}
    assert S.status(str(tmp_path))["exists"] is False
    assert S.top_pets(str(tmp_path)) == []
    assert S.pet_stats(str(tmp_path), 3432) is None
    assert S.suit_stats(str(tmp_path)) == []
    assert S.daily(str(tmp_path)) == []


def test_top_pets_orders_by_matches(tmp_path):
    _make_db(tmp_path / S.DB_NAME, pets=[
        (1, 50, 25, 0.50, 0.00),
        (2, 300, 180, 0.60, 0.10),
        (3, 120, 60, 0.50, 0.00),
    ])
    rows = S.top_pets(str(tmp_path), 2)
    assert [r["monster_id"] for r in rows] == [2, 3]
    assert rows[0]["win_rate"] == 0.60


def test_pet_stats_single(tmp_path):
    _make_db(tmp_path / S.DB_NAME, pets=[(3432, 100, 55, 0.55, 0.05)])
    st = S.pet_stats(str(tmp_path), 3432)
    assert st["matches"] == 100 and st["wins"] == 55
    assert S.pet_stats(str(tmp_path), 9999) is None


def test_suit_stats_and_daily(tmp_path):
    _make_db(
        tmp_path / S.DB_NAME,
        suits=[("漆黑天使", 200, 120, 0.60, 0.10), ("圣光", 80, 32, 0.40, -0.10)],
        days=[("2026-12-01", 100, 55, 7), ("2026-12-02", 120, 60, 8)],
        meta=[("version", "2"), ("day_count", "2"), ("pet_count", "1")],
    )
    suits = S.suit_stats(str(tmp_path), 5)
    assert suits[0]["suit_name"] == "漆黑天使"
    days = S.daily(str(tmp_path), 10)
    assert [d["date"] for d in days] == ["2026-12-01", "2026-12-02"]  # 时间正序
    assert days[0]["players"] == 7


def test_status_reports_meta(tmp_path):
    _make_db(
        tmp_path / S.DB_NAME,
        pets=[(1, 10, 5, 0.5, 0.0)],
        meta=[("version", "2"), ("generated_at_cn", "2026-12-08 04:00"),
              ("day_count", "30"), ("pet_count", "156"), ("suit_count", "21"),
              ("source_matches", "5017"), ("attribution_rate", "0.8740")],
    )
    st = S.status(str(tmp_path))
    assert st["exists"] is True
    assert st["version"] == "2"
    assert st["pets"] == "156" and st["days"] == "30"
    text = S.format_status(str(tmp_path))
    assert "156" in text and "21" in text


def test_format_status_without_db(tmp_path):
    text = S.format_status(str(tmp_path))
    assert "还没有" in text


# ------------------------------------------------------------ 口径守卫

def test_note_warns_matches_is_not_appearances():
    """★ 这句话必须一直在 —— share_pets.matches 被当成出场次数是本项目踩过的口径坑。"""
    note = S.NOTE_MATCHES
    assert "不是出场次数" in note
    assert "累计场次" in note
    assert "win_rate" in note
