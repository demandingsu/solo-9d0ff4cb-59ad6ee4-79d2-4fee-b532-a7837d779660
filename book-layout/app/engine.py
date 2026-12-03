"""定版排版核心引擎（纯函数，不依赖 Web 框架，便于单测）。

规则汇总
========
1. 卷首目录从目录首面编第 1 页，目录占 P 页时正文自第 P+1 页起编。
2. 每章必须从奇数页起：
   - 未印章：排到尽早可用的奇数页，必要时在其前补空白页；
   - 已印章：固定起页保持不变（本身必须是奇数页，否则冲突），页码不被推算挪动。
3. 目录每条按「章名 + 一个空格 + 该章起页号」逐字折行，整条不得跨页。
4. 目录占页 P 会改变正文起页 -> 改变各章起页 -> 页号位数变化 -> 条目行数变化，
   因此需要对 P 做定点搜索，取能排下全部条目的最小 P。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------

@dataclass
class ChapterInput:
    name: str
    body_pages: int
    fixed_start: Optional[int] = None  # 已印章的固定起页；None 表示未印章


@dataclass
class ChapterResult:
    index: int
    name: str
    start_page: int
    end_page: int
    body_pages: int
    fixed_start: Optional[int]
    blank_before: List[int] = field(default_factory=list)


@dataclass
class TocPage:
    page: int
    region: str          # "toc"
    lines: List[str]
    blank: bool


@dataclass
class BodyPage:
    page: int
    region: str          # "body" / "blank"
    chapter: Optional[str]  # 空白页为 None


@dataclass
class LayoutResult:
    toc_pages_used: int
    toc_total_pages: int
    toc: List[TocPage]
    chapters: List[ChapterResult]
    blank_pages: List[int]
    body_pages: List[BodyPage]
    body_start_page: int
    last_page: int


class LayoutConflict(Exception):
    """无法定版的业务冲突。"""


# ---------------------------------------------------------------------------
# 目录折行与分页
# ---------------------------------------------------------------------------

def wrap_entry(name: str, start_page: int, chars_per_line: int) -> List[str]:
    """按「章名 + 空格 + 页号」逐字折行，每个字（含数字、空格）占 1 字。"""
    text = f"{name} {start_page}"
    if chars_per_line <= 0:
        raise LayoutConflict("目录每行字数必须为正整数")
    return [text[i:i + chars_per_line] for i in range(0, len(text), chars_per_line)]


def pack_toc(entry_lines: List[List[str]], lines_per_page: int) -> tuple[List[List[str]], int]:
    """贪心装页：整条不得跨页，放不下就翻页。

    返回 (每页行列表, 占用页数)；某条本身超过单页容量时抛冲突。
    """
    if lines_per_page <= 0:
        raise LayoutConflict("目录每页行数必须为正整数")
    pages: List[List[str]] = [[]]
    for lines in entry_lines:
        if len(lines) > lines_per_page:
            raise LayoutConflict(
                f"目录条目需 {len(lines)} 行，超过单页容量 {lines_per_page} 行，任何目录占页都排不下"
            )
        if len(pages[-1]) + len(lines) > lines_per_page:
            pages.append([])
        pages[-1].extend(lines)
    return pages, len(pages)


# ---------------------------------------------------------------------------
# 正文排版
# ---------------------------------------------------------------------------

def _next_odd(cursor: int) -> int:
    """cursor 为下一可用页，返回不小于它的最小奇数页。"""
    return cursor if cursor % 2 == 1 else cursor + 1


def layout_body(
    chapters: List[ChapterInput], body_start: int
) -> tuple[List[ChapterResult], List[int], int, List[BodyPage]]:
    """按规则排正文。返回 (章结果, 空白页号, 最末页, 逐页信息)。"""
    results: List[ChapterResult] = []
    blanks: List[int] = []
    page_records: List[BodyPage] = []

    cursor = body_start
    for idx, ch in enumerate(chapters):
        if ch.fixed_start is not None:
            fixed = ch.fixed_start
            if fixed % 2 == 0:
                raise LayoutConflict(
                    f"第 {idx + 1} 章《{ch.name}》固定起页 {fixed} 是偶数页，"
                    "各章必须从奇数页起"
                )
            if fixed < body_start:
                raise LayoutConflict(
                    f"第 {idx + 1} 章《{ch.name}》固定起页 {fixed} "
                    f"早于正文起始页 {body_start}（被目录占页覆盖）"
                )
            if fixed < cursor:
                occupied = results[-1]
                raise LayoutConflict(
                    f"第 {idx + 1} 章《{ch.name}》固定起页 {fixed} "
                    f"与前一章《{occupied.name}》第 {occupied.start_page}–{occupied.end_page} 页冲突"
                )
            start = fixed
        else:
            start = _next_odd(cursor)

        # 起页前的空缺即空白页
        for p in range(cursor, start):
            blanks.append(p)
            page_records.append(BodyPage(page=p, region="blank", chapter=None))

        end = start + ch.body_pages - 1
        for p in range(start, end + 1):
            page_records.append(BodyPage(page=p, region="body", chapter=ch.name))

        results.append(
            ChapterResult(
                index=idx,
                name=ch.name,
                start_page=start,
                end_page=end,
                body_pages=ch.body_pages,
                fixed_start=ch.fixed_start,
                blank_before=list(range(cursor, start)),
            )
        )
        cursor = end + 1

    return results, blanks, cursor - 1, page_records


# ---------------------------------------------------------------------------
# 定版：搜索最小目录占页 P
# ---------------------------------------------------------------------------

def _validate(chapters: List[ChapterInput], chars_per_line: int, lines_per_page: int) -> None:
    if not chapters:
        raise LayoutConflict("至少需要一个章")
    if chars_per_line <= 0:
        raise LayoutConflict("目录每行字数必须为正整数")
    if lines_per_page <= 0:
        raise LayoutConflict("目录每页行数必须为正整数")
    seen_fixed: dict[int, str] = {}
    prev_fixed = 0
    for idx, ch in enumerate(chapters):
        if not ch.name:
            raise LayoutConflict(f"第 {idx + 1} 章章名为空")
        if ch.body_pages <= 0:
            raise LayoutConflict(f"第 {idx + 1} 章《{ch.name}》正文页数必须为正整数")
        if ch.fixed_start is not None:
            if ch.fixed_start <= 0:
                raise LayoutConflict(f"第 {idx + 1} 章《{ch.name}》固定起页必须为正整数")
            if ch.fixed_start in seen_fixed:
                raise LayoutConflict(
                    f"第 {idx + 1} 章《{ch.name}》与《{seen_fixed[ch.fixed_start]}》"
                    f"固定起页同为 {ch.fixed_start}，冲突"
                )
            if ch.fixed_start <= prev_fixed:
                raise LayoutConflict(
                    f"第 {idx + 1} 章《{ch.name}》固定起页 {ch.fixed_start} "
                    f"不晚于前一已印章起页 {prev_fixed}，章序与页码矛盾"
                )
            seen_fixed[ch.fixed_start] = ch.name
            prev_fixed = ch.fixed_start


def finalize(
    chapters: List[ChapterInput],
    chars_per_line: int,
    lines_per_page: int,
    max_toc_pages: int = 1000,
) -> LayoutResult:
    """搜索能排下全部目录条目的最小目录占页并定版。"""
    _validate(chapters, chars_per_line, lines_per_page)

    fixed_starts = [c.fixed_start for c in chapters if c.fixed_start is not None]
    # 有已印章时，目录不可能占到其固定起页；上限取最小固定起页 - 1
    cap = min(max_toc_pages, min(fixed_starts) - 1) if fixed_starts else max_toc_pages
    if cap < 1:
        raise LayoutConflict(
            f"存在固定起页为 {min(fixed_starts)} 的已印章，目录至少占 1 页（第 1 页起编），无法定版"
        )

    attempts: List[str] = []
    for p in range(1, cap + 1):
        body_start = p + 1
        # 固定起页/重叠类冲突与目录占页无关（P 增大只会更严重），原样抛出
        body_results, blank_pages, last_page, body_page_records = layout_body(
            chapters, body_start
        )
        entry_lines = [
            wrap_entry(ch.name, res.start_page, chars_per_line)
            for ch, res in zip(chapters, body_results)
        ]
        # pack_toc 在单条超过单页容量时直接抛 LayoutConflict（与 P 无关，向上传播即可）
        packed, toc_used = pack_toc(entry_lines, lines_per_page)

        if toc_used <= p:
            return _build_result(p, packed, body_results, blank_pages, body_page_records,
                                 body_start, last_page)
        attempts.append(f"P={p} 时目录需 {toc_used} 页")

    raise LayoutConflict(
        "搜索至目录占页上限仍排不下全部目录条目（" + "；".join(attempts[-5:]) + "）"
    )


def _build_result(
    p: int,
    packed: List[List[str]],
    body_results: List[ChapterResult],
    blank_pages: List[int],
    body_page_records: List[BodyPage],
    body_start: int,
    last_page: int,
) -> LayoutResult:
    toc: List[TocPage] = []
    for page_no in range(1, p + 1):
        idx = page_no - 1
        if idx < len(packed):
            toc.append(TocPage(page=page_no, region="toc", lines=packed[idx], blank=False))
        else:
            # 为满足定点条件而预留的目录空白面
            toc.append(TocPage(page=page_no, region="toc", lines=[], blank=True))

    # 目录内空白页也计入全书空白页清单
    all_blanks = [t.page for t in toc if t.blank] + blank_pages
    return LayoutResult(
        toc_pages_used=len(packed),
        toc_total_pages=p,
        toc=toc,
        chapters=body_results,
        blank_pages=all_blanks,
        body_pages=body_page_records,
        body_start_page=body_start,
        last_page=last_page,
    )
