"""定版 API：FastAPI 应用。

POST /finalize 输入章序与排版参数，返回最小目录占页下的定版结果；
排不下时返回 409 并说明冲突，不出付印单。
"""
from __future__ import annotations

from typing import List, Optional

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator

from .engine import ChapterInput, LayoutConflict, finalize

app = FastAPI(
    title="图书定版排版 API",
    description=(
        "根据章序、各章正文页数、已印章固定起页及目录版式参数，"
        "求能排下全部目录条目的最少目录占页，并返回逐页目录行、各章起止页与空白页。"
    ),
    version="1.0.0",
)


class ChapterIn(BaseModel):
    name: str = Field(..., description="章名（逐字计数，首尾空白会被去除）", examples=["第一章 萌芽"])
    body_pages: int = Field(..., gt=0, description="该章正文页数（正整数）", examples=[10])
    fixed_start: Optional[int] = Field(
        default=None,
        gt=0,
        description="已印章的固定起页（须为奇数）；未印章填 null 或不传",
        examples=[None],
    )

    @field_validator("name")
    @classmethod
    def _strip_name(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("章名不能为空")
        return v


class FinalizeRequest(BaseModel):
    chapters: List[ChapterIn] = Field(..., min_length=1, description="按输入顺序排列的各章")
    chars_per_line: int = Field(..., gt=0, description="目录每行字数（逐字计数）", examples=[20])
    lines_per_page: int = Field(..., gt=0, description="目录每页行数", examples=[5])


class TocPageOut(BaseModel):
    page: int
    region: str
    lines: List[str]
    blank: bool


class ChapterOut(BaseModel):
    index: int
    name: str
    start_page: int
    end_page: int
    body_pages: int
    fixed_start: Optional[int]
    blank_before: List[int]


class BodyPageOut(BaseModel):
    page: int
    region: str
    chapter: Optional[str]


class FinalizeResponse(BaseModel):
    toc_total_pages: int = Field(..., description="目录占页（满足条件的最小值）")
    toc_pages_used: int = Field(..., description="目录条目实际占用的页数（≤ 目录占页）")
    body_start_page: int
    last_page: int
    toc: List[TocPageOut]
    chapters: List[ChapterOut]
    blank_pages: List[int] = Field(..., description="全书空白页页号（含目录预留空白面）")
    body_pages: List[BodyPageOut]


def _to_response(result) -> FinalizeResponse:
    return FinalizeResponse(
        toc_total_pages=result.toc_total_pages,
        toc_pages_used=result.toc_pages_used,
        body_start_page=result.body_start_page,
        last_page=result.last_page,
        toc=[TocPageOut(**vars(t)) for t in result.toc],
        chapters=[ChapterOut(**vars(c)) for c in result.chapters],
        blank_pages=result.blank_pages,
        body_pages=[BodyPageOut(**vars(b)) for b in result.body_pages],
    )


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.post("/finalize", response_model=FinalizeResponse, responses={409: {"description": "排版冲突"}})
def do_finalize(req: FinalizeRequest):
    chapters = [
        ChapterInput(name=c.name, body_pages=c.body_pages, fixed_start=c.fixed_start)
        for c in req.chapters
    ]
    try:
        result = finalize(chapters, req.chars_per_line, req.lines_per_page)
    except LayoutConflict as exc:
        return JSONResponse(status_code=409, content={"conflict": str(exc)})
    return _to_response(result)
