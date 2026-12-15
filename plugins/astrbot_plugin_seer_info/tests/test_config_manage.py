# -*- coding: utf-8 -*-
"""投稿「改署名 / 清备注 / 删一套」的离线测试（2026-11-28 加，11-29 补清备注）。

背景：群友想换署名，bot 答「我删不了配置图，你重新投一遍」；重传之后署名是新的，
但旧那套还在 → 两套并存。根因两条：

① `remark()` 里 `作者:X` **既是定位条件又是新值**（先按作者名找 target，再写 author=X），
   所以「把 A 改成 B」永远匹配不到 —— B 还不在现有作者里；
② 压根没有删除能力。

补上的是两个**按序号**操作的方法：`set_meta()` / `delete_variant()`。

★ 2026-11-29 bot 复验又抓到一条：备注**清不掉** —— `merge_meta()` 是 `note or base.note`，
  空串等于「没传」。所以 `set_meta` 不用它了：**None = 不动，"" = 清空**。
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]           # 工作区根
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from astrbot_plugin_seer_info.core.pet_config_handler import (  # noqa: E402
    PetConfigHandler,
)

PET = 4766


def _make(tmp_path: Path, authors: list[str], notes: list[str] | None = None) -> PetConfigHandler:
    h = PetConfigHandler(tmp_path, uploaders=["111"])
    folder = h.root / str(PET)
    folder.mkdir(parents=True, exist_ok=True)
    notes = notes or [f"第{i}套" for i in range(1, len(authors) + 1)]
    for i, a in enumerate(authors, 1):
        (folder / f"{i}.png").write_bytes(b"png")
        (folder / f"{i}.json").write_text(
            json.dumps({"author": a, "note": notes[i - 1], "uploader": "111",
                        "updated_at": "2026-11-28"}, ensure_ascii=False),
            encoding="utf-8",
        )
    return h


# ── 改署名：按序号定位，不受作者名影响 ──────────────────────────────────
def test_set_meta_renames_by_index(tmp_path):
    h = _make(tmp_path, ["老名字", "另一个"])
    meta = h.set_meta(PET, 1, author="新名字")
    assert meta is not None and meta.author == "新名字"
    assert meta.note == "第1套"                      # 没传 note = 不动
    assert h.variants(PET)[0].meta.author == "新名字"
    assert h.variants(PET)[1].meta.author == "另一个"      # 别的套不受影响


def test_set_meta_keeps_image(tmp_path):
    h = _make(tmp_path, ["A"])
    before = h.variants(PET)[0].image.read_bytes()
    h.set_meta(PET, 1, note="改成这个备注")
    assert h.variants(PET)[0].meta.note == "改成这个备注"
    assert h.variants(PET)[0].meta.author == "A"
    assert h.variants(PET)[0].image.read_bytes() == before


# ── 清备注：空串必须真的清掉（bot 2026-11-29 报的坑）──────────────────
def test_set_meta_can_clear_note(tmp_path):
    h = _make(tmp_path, ["A"], notes=["原来有备注"])
    meta = h.set_meta(PET, 1, note="")
    assert meta is not None and meta.note == ""
    assert h.variants(PET)[0].meta.note == ""
    assert h.variants(PET)[0].meta.author == "A"      # 署名不受影响


def test_set_meta_none_means_untouched(tmp_path):
    h = _make(tmp_path, ["A"], notes=["留着"])
    meta = h.set_meta(PET, 1)
    assert meta is not None and meta.note == "留着" and meta.author == "A"


def test_set_meta_rename_and_clear_note_together(tmp_path):
    h = _make(tmp_path, ["旧名"], notes=["旧备注"])
    meta = h.set_meta(PET, 1, author="新名", note="")
    assert meta is not None
    assert meta.author == "新名" and meta.note == ""


# ── 删一套：删完序号必须连续（不然查询会显示 1/2、3/2）──────────────────
def test_delete_middle_reindexes(tmp_path):
    h = _make(tmp_path, ["A", "B", "C"])
    gone = h.delete_variant(PET, 2)
    assert gone is not None and gone.author == "B"
    assert gone.note == "第2套"                      # 回显原来的备注，方便核对
    left = h.variants(PET)
    assert [v.index for v in left] == [1, 2]
    assert [v.meta.author for v in left] == ["A", "C"]


def test_delete_first_then_rest(tmp_path):
    h = _make(tmp_path, ["A", "B"])
    assert h.delete_variant(PET, 1).author == "A"
    assert [v.meta.author for v in h.variants(PET)] == ["B"]
    assert h.delete_variant(PET, 1).author == "B"
    assert h.variants(PET) == []


def test_delete_missing_index_is_noop(tmp_path):
    h = _make(tmp_path, ["A"])
    assert h.delete_variant(PET, 9) is None
    assert len(h.variants(PET)) == 1
