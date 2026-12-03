"""定版引擎与 API 自测。

重点自测项：
1. 页号跨位数（99→101，2 位升 3 位）引起条目行数变化，最小目录占页随之改变；
2. 已印章固定起页的保持、补白与各类冲突（偶数、被目录覆盖、与前章重叠）；
3. 整条目录不得跨页；排不下时返回 409，不出付印单。
"""
from __future__ import annotations

import pytest

from app.engine import (
    ChapterInput,
    LayoutConflict,
    finalize,
    layout_body,
    pack_toc,
    wrap_entry,
)


def ch(name: str, pages: int, fixed=None) -> ChapterInput:
    return ChapterInput(name=name, body_pages=pages, fixed_start=fixed)


# ---------------------------------------------------------------------------
# 基础折行与装页
# ---------------------------------------------------------------------------

def test_wrap_entry_counts_every_character():
    # 「第一章 9」共 5 字（章名 3 + 空格 1 + 页号 1）
    assert wrap_entry("第一章", 9, 3) == ["第一章", " 9"]
    # 页号跨位数：同样 3 字/行，100 比 99 多折一行
    assert wrap_entry("章", 99, 3) == ["章 9", "9"]
    assert wrap_entry("章", 100, 3) == ["章 1", "00"]


def test_pack_never_splits_entry_across_pages():
    # 每页 4 行：条目 A 3 行，条目 B 2 行 -> A 占第 1 页，B 翻到第 2 页
    pages, n = pack_toc([["a", "b", "c"], ["d", "e"]], lines_per_page=4)
    assert n == 2
    assert pages == [["a", "b", "c"], ["d", "e"]]


def test_entry_taller_than_page_is_conflict():
    with pytest.raises(LayoutConflict, match="超过单页容量"):
        pack_toc([["x"] * 6], lines_per_page=5)


# ---------------------------------------------------------------------------
# 正文排版：奇数页起、补空白页、固定起页
# ---------------------------------------------------------------------------

def test_body_odd_start_and_blank_page():
    # 目录占 1 页 -> 正文从 2 开始；未印章必须从最早奇数页 3 起，第 2 页为空白
    results, blanks, last, records = layout_body(
        [ch("第一章", 2), ch("第二章", 1)], body_start=2
    )
    assert results[0].start_page == 3 and results[0].end_page == 4
    assert blanks == [2]
    # 第一章占 3-4（末页偶），第二章从下一奇数页 5 起
    assert results[1].start_page == 5 and results[1].end_page == 5
    assert last == 5
    assert records[0].region == "blank" and records[0].chapter is None


def test_body_fixed_start_kept_with_gap_as_blanks():
    # 第二章固定 9 页起；第一章 3-4，5-8 全为空白
    results, blanks, last, _ = layout_body(
        [ch("第一章", 2), ch("第二章", 3, fixed=9)], body_start=3
    )
    assert results[1].start_page == 9 and results[1].end_page == 11
    assert blanks == [5, 6, 7, 8]
    assert last == 11


def test_body_fixed_even_page_conflict():
    with pytest.raises(LayoutConflict, match="偶数页"):
        layout_body([ch("已印章", 2, fixed=8)], body_start=3)


def test_body_fixed_overlap_conflict():
    with pytest.raises(LayoutConflict, match="冲突"):
        layout_body(
            [ch("第一章", 4), ch("第二章", 1, fixed=5)], body_start=3
        )


# ---------------------------------------------------------------------------
# 定版：最小目录占页搜索
# ---------------------------------------------------------------------------

def test_finalize_minimal_p_basic():
    # 每行 20 字、每页 5 行：两条各 1 行，P=1 即可
    res = finalize([ch("第一章", 2), ch("第二章", 2)], chars_per_line=20, lines_per_page=5)
    assert res.toc_total_pages == 1
    assert res.body_start_page == 2
    assert res.toc[0].lines == ["第一章 3", "第二章 5"]
    assert [c.start_page for c in res.chapters] == [3, 5]
    assert res.blank_pages == [2]


def test_finalize_grows_p_until_entries_fit():
    # 8 章、每页 3 行、每条 1 行 -> 需要 3 页目录
    chapters = [ch(f"第{i}章", 1) for i in range(1, 9)]
    res = finalize(chapters, chars_per_line=20, lines_per_page=3)
    assert res.toc_total_pages == 3
    assert res.toc_pages_used == 3
    assert res.body_start_page == 4
    # 正文起于偶数 4 -> 第一章补白后从 5 起
    assert res.chapters[0].start_page == 5
    assert 4 in res.blank_pages


def test_finalize_entry_does_not_split_across_toc_pages():
    # 章名 8 字 + 空格 + 1 位页号 = 10 字，每行 5 字 -> 每条 2 行；
    # 每页 3 行：两条 4 行且均不可跨页 -> 需要 2 页，每页各 2 行
    res = finalize(
        [ch("很长的第一章名字", 1), ch("很长的第二章名字", 1)],
        chars_per_line=5,
        lines_per_page=3,
    )
    assert res.toc_total_pages == 2
    assert [len(p.lines) for p in res.toc] == [2, 2]
    # 折行单元拼回应为完整条目文本
    assert "".join(res.toc[0].lines) == "很长的第一章名字 3"


# ---------------------------------------------------------------------------
# 重点：页号跨位数（99 -> 101，2 位页号升 3 位）
# ---------------------------------------------------------------------------

def test_digit_crossing_99_to_101_changes_entry_height():
    """章名 6 字、每行 3 字：2 位页号条目恰 3 行，3 位页号条目变 4 行。"""
    name = "甲" * 6  # 条目长度 = 6 + 1 + 页号位数

    # P=1：正文起 2，补白后起页 3，98 页章排到第 100 页
    res = finalize([ch(name, 98)], chars_per_line=3, lines_per_page=10)
    assert res.toc_total_pages == 1
    assert res.chapters[0].start_page == 3
    assert res.chapters[0].end_page == 100
    # 起页 3（1 位）：条目 8 字 -> 3 行
    assert len(res.toc[0].lines) == 3

    # 同样版式收紧到每页 3 行：3 行条目在 P=1 恰好排下
    tight = finalize([ch(name, 98)], chars_per_line=3, lines_per_page=3)
    assert tight.toc_total_pages == 1

    # 直接验证跨位数：起页 99（2 位）= 9 字 -> 3 行；起页 101（3 位）= 10 字 -> 4 行
    r99, _, _, _ = layout_body([ch(name, 98)], body_start=98)
    assert r99[0].start_page == 99
    assert len(wrap_entry(name, 99, 3)) == 3
    r101, _, _, _ = layout_body([ch(name, 98)], body_start=100)
    assert r101[0].start_page == 101
    assert len(wrap_entry(name, 101, 3)) == 4

    # 端到端：固定起页 101 + 每页 3 行 -> 条目 4 行单页放不下；
    # 且 P>=2 时 98 页章会越过固定起页 101 -> 无可行 P，报冲突
    with pytest.raises(LayoutConflict):
        finalize([ch(name, 98, fixed=101)], chars_per_line=3, lines_per_page=3)


def test_digit_crossing_drives_minimal_p_up():
    """跨位数（2 位页号 -> 3 位页号）使目录条目增高，进而抬高最小目录占页。

    构造：甲章 96 页 + 乙章（4 字章名）1 页。
    每行 7 字、每页 2 行：
      - 页号 1/2 位时乙条目 7 字 = 1 行；页号 3 位时 8 字 = 2 行（整条占满一页）。
    """
    name2 = "乙" * 4
    chapters = [ch("甲", 96), ch(name2, 1)]

    # 非固定：P=1 时正文起 2，甲 3-98、乙奇数页 99 起（2 位页号，条目 1 行）
    # 甲条目「甲 3」3 字 1 行 + 乙条目 1 行 = 2 行，恰好 1 页 -> 最小 P=1
    res = finalize(chapters, chars_per_line=7, lines_per_page=2)
    assert res.toc_total_pages == 1
    assert res.chapters[0].start_page == 3
    assert res.chapters[1].start_page == 99
    assert len(res.toc[0].lines) == 2

    # 把乙章固定到 101（3 位页号）：乙条目变 2 行，1+2=3 行 > 每页 2 行
    # 且整条不得跨页 -> 必须翻页，最小 P=2；固定页码 101 保持不变
    fixed = finalize(
        [ch("甲", 96), ch(name2, 1, fixed=101)],
        chars_per_line=7,
        lines_per_page=2,
    )
    assert fixed.toc_total_pages == 2
    assert fixed.chapters[0].start_page == 3          # 甲仍 3-98
    assert fixed.chapters[1].start_page == 101        # 已印章页码原样保持
    # 99、100 为固定章之前的空白页
    assert 99 in fixed.blank_pages and 100 in fixed.blank_pages
    # 第 1 页只放甲条目（1 行），乙条目 2 行整体在第 2 页，未跨页
    assert fixed.toc[0].lines == ["甲 3"]
    assert len(fixed.toc[1].lines) == 2
    assert "".join(fixed.toc[1].lines) == f"{name2} 101"


# ---------------------------------------------------------------------------
# 已印页冲突
# ---------------------------------------------------------------------------

def test_fixed_start_covered_by_toc_conflict():
    # 单章固定起页 5：长条目在每页 1 行下需 5 页目录；
    # P=1..4 都排不下，而 P=5 起目录会覆盖第 5 页 -> 报排不下冲突
    name = "子" * 18  # 条目 18+1+1=20 字，每行 4 字 -> 5 行
    with pytest.raises(LayoutConflict, match="超过单页容量"):
        finalize([ch(name, 1, fixed=5)], chars_per_line=4, lines_per_page=1)


def test_fixed_start_too_small_conflict():
    with pytest.raises(LayoutConflict):
        finalize([ch("甲", 1, fixed=1)], chars_per_line=20, lines_per_page=5)


def test_fixed_overlap_end_to_end_conflict():
    # 第一章 3-8 共 6 页，第二章却固定第 7 页起 -> 重叠
    with pytest.raises(LayoutConflict, match="冲突"):
        finalize(
            [ch("甲", 6), ch("乙", 1, fixed=7)],
            chars_per_line=20,
            lines_per_page=5,
        )


def test_fixed_chapter_preserves_page_number():
    res = finalize(
        [ch("甲", 2), ch("乙", 2, fixed=11)],
        chars_per_line=20,
        lines_per_page=5,
    )
    # 目录 1 页，正文起 2：第一章 3-4；乙固定 11，5-10 补白
    assert res.chapters[1].start_page == 11 and res.chapters[1].end_page == 12
    assert res.blank_pages == [2, 5, 6, 7, 8, 9, 10]


def test_duplicate_and_out_of_order_fixed_starts_conflict():
    with pytest.raises(LayoutConflict, match="同为 11"):
        finalize(
            [ch("甲", 1, fixed=11), ch("乙", 1, fixed=11)],
            chars_per_line=20, lines_per_page=5,
        )
    with pytest.raises(LayoutConflict, match="章序与页码矛盾"):
        finalize(
            [ch("甲", 1, fixed=15), ch("乙", 1, fixed=11)],
            chars_per_line=20, lines_per_page=5,
        )


def test_fixed_point_is_idempotent():
    """定版结果再喂回引擎（已印章全部固定到算出的起页），页码与目录占页必须不变。"""
    chapters = [ch(f"第{i}章", i + 1) for i in range(6)]
    first = finalize(chapters, chars_per_line=8, lines_per_page=3)
    frozen = [
        ch(c.name, c.body_pages, fixed=c.start_page) for c in first.chapters
    ]
    second = finalize(frozen, chars_per_line=8, lines_per_page=3)
    assert second.toc_total_pages == first.toc_total_pages
    assert [c.start_page for c in second.chapters] == [c.start_page for c in first.chapters]
    assert [c.end_page for c in second.chapters] == [c.end_page for c in first.chapters]
    assert second.blank_pages == first.blank_pages
    assert [p.lines for p in second.toc] == [p.lines for p in first.toc]


# ---------------------------------------------------------------------------
# API 层（含 409 不出付印单）
# ---------------------------------------------------------------------------

def test_api_200_payload():
    from fastapi.testclient import TestClient
    from app.main import app

    client = TestClient(app)
    payload = {
        "chapters": [
            {"name": "第一章 萌芽", "body_pages": 3},
            {"name": "第二章 生长", "body_pages": 2, "fixed_start": 9},
        ],
        "chars_per_line": 20,
        "lines_per_page": 5,
    }
    r = client.post("/finalize", json=payload)
    assert r.status_code == 200
    data = r.json()
    assert data["toc_total_pages"] == 1
    assert data["chapters"][1]["start_page"] == 9
    assert data["toc"][0]["lines"][0].startswith("第一章 萌芽 ")
    # /docs 可访问
    assert client.get("/docs").status_code == 200


def test_api_409_on_conflict_no_press_sheet():
    from fastapi.testclient import TestClient
    from app.main import app

    client = TestClient(app)
    payload = {
        "chapters": [{"name": "甲", "body_pages": 1, "fixed_start": 8}],
        "chars_per_line": 20,
        "lines_per_page": 5,
    }
    r = client.post("/finalize", json=payload)
    assert r.status_code == 409
    assert "偶数页" in r.json()["conflict"]
    assert "toc" not in r.json()  # 排不下不出付印单


def test_api_validation_error_on_bad_params():
    from fastapi.testclient import TestClient
    from app.main import app

    client = TestClient(app)
    r = client.post(
        "/finalize",
        json={"chapters": [{"name": "甲", "body_pages": 0}],
              "chars_per_line": 20, "lines_per_page": 5},
    )
    assert r.status_code == 422
