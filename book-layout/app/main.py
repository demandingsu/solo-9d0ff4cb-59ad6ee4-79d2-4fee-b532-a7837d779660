"""定版与封皮适配 API：FastAPI 应用。

POST /finalize      输入章序与排版参数，返回最小目录占页下的定版结果；
                    排不下时返回 409 并说明冲突，不出付印单。
封皮适配（厚度单位均为微米，区间一律含端点）：
POST /paper-batches                 登记/更新单个纸批的单叶厚度上下限
GET  /paper-batches                 查看全部纸批
PUT  /paper-batches/corrections     一次更正多个纸批；一处无效整批退回
POST /volumes                       按 /finalize 末页号登记书册与封皮厚度范围
GET  /volumes                       查看全部书册
POST /cover-fit/query               一次查多册，返回书芯厚度区间与封皮判定
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from typing import List, Optional

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator

from .binding import (
    DECISION_LABELS,
    BindingError,
    SegmentInput,
    block_thickness_range,
    cover_decision,
    leaf_count,
    normalize_segments,
)
from .engine import ChapterInput, LayoutConflict, finalize
from .storage import Store


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 库路径由 storage.Store 按 BOOK_LAYOUT_DB 环境变量解析，默认 /data/book-layout.db
    app.state.store = Store()
    yield


app = FastAPI(
    title="图书定版排版与封皮适配 API",
    description=(
        "根据章序、各章正文页数、已印章固定起页及目录版式参数，求能排下全部目录条目的"
        "最少目录占页，并返回逐页目录行、各章起止页与空白页；另按 /finalize 的末页号"
        "折算书芯叶数，结合纸批单叶厚度与封皮允许厚度，判定备好的封皮能否使用。"
    ),
    version="1.1.0",
    lifespan=lifespan,
)


def get_store(request: Request) -> Store:
    return request.app.state.store


# ---------------------------------------------------------------------------
# /finalize 原有模型与路由
# ---------------------------------------------------------------------------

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
    blank_pages: List[int] = Field(..., description="全书空白页号（含目录预留空白面）")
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


# ---------------------------------------------------------------------------
# 封皮适配：请求/响应模型
# ---------------------------------------------------------------------------

class BatchIn(BaseModel):
    batch_id: str = Field(..., description="纸批号（非空，首尾空白会被去除）", examples=["P-A4-80g"])
    leaf_thickness_min: int = Field(..., gt=0, description="单叶厚度下限（微米，正整数）", examples=[90])
    leaf_thickness_max: int = Field(..., gt=0, description="单叶厚度上限（微米，正整数，≥ 下限）", examples=[110])


class BatchOut(BaseModel):
    batch_id: str
    leaf_thickness_min: int
    leaf_thickness_max: int
    updated_at: Optional[str] = None


class BatchCorrectionIn(BaseModel):
    batch_id: str = Field(..., description="待更正纸批号（必须已登记）")
    leaf_thickness_min: int = Field(..., gt=0, description="更正后的单叶厚度下限（微米）")
    leaf_thickness_max: int = Field(..., gt=0, description="更正后的单叶厚度上限（微米，≥ 下限）")


class BatchCorrectionRequest(BaseModel):
    corrections: List[BatchCorrectionIn] = Field(
        ..., min_length=1, description="一次提交的多个纸批更正；任一无效则整批退回"
    )


class SegmentIn(BaseModel):
    batch_id: str = Field(..., description="该叶段使用的纸批号（须已登记）")
    start_leaf: int = Field(..., ge=1, description="段起始叶号（1 基，含端点）")
    end_leaf: int = Field(..., ge=1, description="段结束叶号（1 基，含端点，≥ 起始叶号）")


class VolumeIn(BaseModel):
    volume_id: str = Field(..., description="书册号（非空，首尾空白会被去除）")
    last_page: int = Field(
        ..., gt=0,
        description="/finalize 返回的末页号；从第 1 页起每两页一叶，奇数末页也算整叶",
        examples=[127],
    )
    cover_thickness_min: int = Field(..., gt=0, description="封皮允许书芯厚度下限（微米）")
    cover_thickness_max: int = Field(..., gt=0, description="封皮允许书芯厚度上限（微米，≥ 下限）")
    segments: List[SegmentIn] = Field(
        ..., min_length=1,
        description="连续叶段分配：从第 1 叶无缝铺到末叶，每叶恰好归一批，可与别册共用纸批",
    )


class SegmentOut(BaseModel):
    ord: int
    batch_id: str
    start_leaf: int
    end_leaf: int
    leaves: int = Field(..., description="该段叶数")


class VolumeOut(BaseModel):
    volume_id: str
    last_page: int
    leaves: int
    cover_thickness_min: int
    cover_thickness_max: int
    segments: List[SegmentOut]


class CoverFitQuery(BaseModel):
    volume_ids: List[str] = Field(
        ..., min_length=1, description="一次查询的多册书册号；各册共用同一份已生效纸厚数据"
    )


class FitResultOut(BaseModel):
    volume_id: str
    leaves: int = Field(..., description="按末页号折算的书芯叶数")
    last_page: int
    cover_thickness_range: List[int] = Field(..., description="封皮允许厚度闭区间 [下限, 上限]（微米）")
    block_thickness_min: int = Field(..., description="按实际用纸算出的书芯厚度下限（微米）")
    block_thickness_max: int = Field(..., description="按实际用纸算出的书芯厚度上限（微米）")
    segments: List[SegmentOut]
    decision: str = Field(
        ...,
        description="usable=封皮可用；replace_cover=更换封皮；measure_block=先量书芯",
    )
    decision_label: str
    reason: str


def _binding_error(exc: BindingError) -> JSONResponse:
    return JSONResponse(status_code=400, content={"error": str(exc)})


# ---------------------------------------------------------------------------
# 路由：健康检查与定版
# ---------------------------------------------------------------------------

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


# ---------------------------------------------------------------------------
# 路由：纸批登记与更正
# ---------------------------------------------------------------------------

@app.post("/paper-batches", response_model=BatchOut,
          responses={400: {"description": "厚度区间无效，未写入"}})
def upsert_paper_batch(req: BatchIn, request: Request):
    try:
        get_store(request).upsert_batch(
            req.batch_id, req.leaf_thickness_min, req.leaf_thickness_max
        )
    except BindingError as exc:
        return _binding_error(exc)
    return BatchOut(
        batch_id=req.batch_id.strip(),
        leaf_thickness_min=req.leaf_thickness_min,
        leaf_thickness_max=req.leaf_thickness_max,
    )


@app.get("/paper-batches", response_model=List[BatchOut])
def list_paper_batches(request: Request):
    return [
        BatchOut(
            batch_id=r["batch_id"],
            leaf_thickness_min=r["t_min"],
            leaf_thickness_max=r["t_max"],
            updated_at=r["updated_at"],
        )
        for r in get_store(request).list_batches()
    ]


@app.put("/paper-batches/corrections", response_model=List[BatchOut],
         responses={400: {"description": "存在无效更正，整批退回，原数据照旧"}})
def correct_paper_batches(req: BatchCorrectionRequest, request: Request):
    try:
        rows = get_store(request).correct_batches(
            [
                (c.batch_id, c.leaf_thickness_min, c.leaf_thickness_max)
                for c in req.corrections
            ]
        )
    except BindingError as exc:
        return _binding_error(exc)
    return [
        BatchOut(
            batch_id=r["batch_id"],
            leaf_thickness_min=r["t_min"],
            leaf_thickness_max=r["t_max"],
            updated_at=r["updated_at"],
        )
        for r in rows
    ]


# ---------------------------------------------------------------------------
# 路由：书册登记
# ---------------------------------------------------------------------------

def _segment_out(seg: SegmentInput | dict) -> SegmentOut:
    if isinstance(seg, SegmentInput):
        return SegmentOut(
            ord=0,
            batch_id=seg.batch_id,
            start_leaf=seg.start_leaf,
            end_leaf=seg.end_leaf,
            leaves=seg.end_leaf - seg.start_leaf + 1,
        )
    return SegmentOut(
        ord=seg["ord"],
        batch_id=seg["batch_id"],
        start_leaf=seg["start_leaf"],
        end_leaf=seg["end_leaf"],
        leaves=seg["end_leaf"] - seg["start_leaf"] + 1,
    )


@app.post("/volumes", response_model=VolumeOut,
          responses={400: {"description": "叶段/封皮区间校验失败，未写入"}})
def register_volume(req: VolumeIn, request: Request):
    try:
        leaves = leaf_count(req.last_page)
        segments = normalize_segments(
            [s.model_dump() for s in req.segments], leaves
        )
        get_store(request).register_volume(
            req.volume_id,
            req.last_page,
            leaves,
            req.cover_thickness_min,
            req.cover_thickness_max,
            segments,
        )
    except BindingError as exc:
        return _binding_error(exc)
    return VolumeOut(
        volume_id=req.volume_id.strip(),
        last_page=req.last_page,
        leaves=leaves,
        cover_thickness_min=req.cover_thickness_min,
        cover_thickness_max=req.cover_thickness_max,
        segments=[
            SegmentOut(
                ord=i,
                batch_id=s.batch_id,
                start_leaf=s.start_leaf,
                end_leaf=s.end_leaf,
                leaves=s.end_leaf - s.start_leaf + 1,
            )
            for i, s in enumerate(segments, start=1)
        ],
    )


@app.get("/volumes", response_model=List[VolumeOut])
def list_volumes(request: Request):
    out: List[VolumeOut] = []
    for r in get_store(request).list_volumes():
        out.append(
            VolumeOut(
                volume_id=r["volume_id"],
                last_page=r["last_page"],
                leaves=r["leaves"],
                cover_thickness_min=r["cover_min"],
                cover_thickness_max=r["cover_max"],
                segments=[_segment_out(s) for s in r["segments"]],
            )
        )
    return out


# ---------------------------------------------------------------------------
# 路由：封皮适配查询（一次多册，同一纸厚快照）
# ---------------------------------------------------------------------------

@app.post("/cover-fit/query", response_model=List[FitResultOut],
          responses={400: {"description": "存在未登记/重复书册号，整次查询不执行"}})
def query_cover_fit(req: CoverFitQuery, request: Request):
    try:
        rows = get_store(request).query_volumes(req.volume_ids)
    except BindingError as exc:
        return _binding_error(exc)

    results: List[FitResultOut] = []
    for row in rows:
        segments = [
            SegmentInput(
                batch_id=s["batch_id"],
                start_leaf=s["start_leaf"],
                end_leaf=s["end_leaf"],
            )
            for s in row["segments"]
        ]
        batch_ranges = {
            bid: tuple(v) for bid, v in row["batch_ranges"].items()
        }
        block_min, block_max = block_thickness_range(segments, batch_ranges)
        cover_min, cover_max = row["cover_range"]
        decision = cover_decision(block_min, block_max, cover_min, cover_max)

        if decision == "usable":
            reason = (
                f"书芯厚度区间 [{block_min}, {block_max}] 微米完全落在封皮允许区间 "
                f"[{cover_min}, {cover_max}] 微米内（含端点），封皮可用"
            )
        elif decision == "replace_cover":
            reason = (
                f"书芯厚度区间 [{block_min}, {block_max}] 微米与封皮允许区间 "
                f"[{cover_min}, {cover_max}] 微米完全不相交，需更换封皮"
            )
        else:
            reason = (
                f"书芯厚度区间 [{block_min}, {block_max}] 微米与封皮允许区间 "
                f"[{cover_min}, {cover_max}] 微米部分相交，先量书芯再定"
            )

        results.append(
            FitResultOut(
                volume_id=row["volume_id"],
                leaves=row["leaves"],
                last_page=row["last_page"],
                cover_thickness_range=[cover_min, cover_max],
                block_thickness_min=block_min,
                block_thickness_max=block_max,
                segments=[_segment_out(s) for s in row["segments"]],
                decision=decision,
                decision_label=DECISION_LABELS[decision],
                reason=reason,
            )
        )
    return results
