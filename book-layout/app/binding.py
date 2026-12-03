"""封皮适配核心引擎（纯函数，不依赖 Web 框架与数据库，便于单测）。

术语与规则
==========
1. 叶（leaf）：从第 1 页起每两页算一叶，目录页与补白页一律计入；
   末页为奇数时最后一叶只有一面，仍算一整叶。
   => 叶数 = (末页号 + 1) // 2。
2. 每册书按「连续叶段」分配纸批：每叶恰好归一批；段用 1 基闭区间
   [start_leaf, end_leaf] 表示，必须与叶数完全铺满 1..N 且无重叠无空隙。
3. 纸批按单叶厚度（微米）登记闭区间 [t_min, t_max]；同一纸批可被多册共用。
4. 书芯厚度 = 各段（叶数 × 该批单叶厚度）之和；区间含端点。
5. 封皮登记允许的书芯厚度闭区间 [c_min, c_max]：
   - 书芯厚度区间完全落在封皮区间内            -> 封皮可用；
   - 书芯厚度区间与封皮区间完全不相交          -> 更换封皮；
   - 其余（部分相交，含仅端点相接以外的交叠）  -> 先量书芯。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import List, Mapping, Sequence, Tuple

# 判定结果常量（API 原样返回，附中文说明）
DECISION_USABLE = "usable"          # 书芯厚度范围全在封皮允许范围内
DECISION_REPLACE_COVER = "replace_cover"  # 两区间完全不相交
DECISION_MEASURE_BLOCK = "measure_block"  # 部分相交，先量书芯

DECISION_LABELS = {
    DECISION_USABLE: "封皮可用",
    DECISION_REPLACE_COVER: "更换封皮",
    DECISION_MEASURE_BLOCK: "先量书芯",
}


class BindingError(ValueError):
    """封皮适配业务校验失败（整批退回，不改动任何已生效数据）。"""


# ---------------------------------------------------------------------------
# 叶数
# ---------------------------------------------------------------------------

def leaf_count(last_page: int) -> int:
    """按 /finalize 返回的末页号求书芯叶数。

    从第 1 页起每两页一叶；末页为奇数时最后一叶也算一整叶。
    """
    if not isinstance(last_page, int) or isinstance(last_page, bool):
        raise BindingError("末页号必须为整数")
    if last_page <= 0:
        raise BindingError("末页号必须为正整数")
    return (last_page + 1) // 2


# ---------------------------------------------------------------------------
# 连续叶段校验与展开
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SegmentInput:
    """一段连续叶段：[start_leaf, end_leaf]（1 基闭区间）使用纸批 batch_id。"""
    batch_id: str
    start_leaf: int
    end_leaf: int


def normalize_segments(
    raw_segments: Sequence[Mapping[str, object]], leaves: int
) -> List[SegmentInput]:
    """校验叶段并归一化。

    要求：至少一段；段内端点为正整数且 start <= end；段按输入顺序必须从
    第 1 叶无缝铺到第 leaves 叶（无重叠、无空隙、不越界）。
    """
    if leaves <= 0:
        raise BindingError("书芯叶数必须为正整数")
    if not raw_segments:
        raise BindingError("至少需要一个叶段")

    normalized: List[SegmentInput] = []
    expect = 1
    for i, seg in enumerate(raw_segments, start=1):
        batch_id = seg.get("batch_id")
        start = seg.get("start_leaf")
        end = seg.get("end_leaf")
        if not isinstance(batch_id, str) or not batch_id.strip():
            raise BindingError(f"第 {i} 段缺少有效的纸批号 batch_id")
        if not isinstance(start, int) or isinstance(start, bool):
            raise BindingError(f"第 {i} 段起始叶号必须为整数")
        if not isinstance(end, int) or isinstance(end, bool):
            raise BindingError(f"第 {i} 段结束叶号必须为整数")
        if start <= 0 or end <= 0:
            raise BindingError(f"第 {i} 段叶号必须为正整数")
        if start > end:
            raise BindingError(f"第 {i} 段起始叶号 {start} 大于结束叶号 {end}")
        if start != expect:
            if start < expect:
                raise BindingError(
                    f"第 {i} 段（{start}-{end} 叶）与前段重叠，每叶恰好归一批"
                )
            raise BindingError(
                f"第 {i} 段从第 {start} 叶开始，与前段之间第 {expect}-{start - 1} 叶未分配"
            )
        normalized.append(SegmentInput(batch_id=batch_id.strip(), start_leaf=start, end_leaf=end))
        expect = end + 1

    if expect != leaves + 1:
        raise BindingError(
            f"叶段只铺到第 {expect - 1} 叶，书芯共 {leaves} 叶，"
            "每叶必须恰好归一批"
        )
    return normalized


# ---------------------------------------------------------------------------
# 厚度区间
# ---------------------------------------------------------------------------

def validate_thickness_range(t_min: int, t_max: int, *, what: str) -> None:
    """校验单叶厚度/封皮厚度闭区间：正整数且下限不大于上限（含端点相等）。"""
    if not isinstance(t_min, int) or isinstance(t_min, bool):
        raise BindingError(f"{what}厚度下限必须为整数（微米）")
    if not isinstance(t_max, int) or isinstance(t_max, bool):
        raise BindingError(f"{what}厚度上限必须为整数（微米）")
    if t_min <= 0 or t_max <= 0:
        raise BindingError(f"{what}厚度必须为正整数（微米）")
    if t_min > t_max:
        raise BindingError(
            f"{what}厚度区间无效：下限 {t_min} 大于上限 {t_max}（微米）"
        )


def block_thickness_range(
    segments: Sequence[SegmentInput],
    batch_ranges: Mapping[str, Tuple[int, int]],
) -> Tuple[int, int]:
    """按实际用纸（叶段 + 纸批单叶厚度）求书芯厚度闭区间。

    厚度可加，区间端点分别取各段上下限之和；区间含端点。
    任一引用纸批未登记即报错（调用方应保证已存在）。
    """
    total_min = 0
    total_max = 0
    for seg in segments:
        if seg.batch_id not in batch_ranges:
            raise BindingError(f"纸批 {seg.batch_id} 未登记，无法计算书芯厚度")
        b_min, b_max = batch_ranges[seg.batch_id]
        n = seg.end_leaf - seg.start_leaf + 1
        total_min += n * b_min
        total_max += n * b_max
    return total_min, total_max


def cover_decision(
    block_min: int, block_max: int, cover_min: int, cover_max: int
) -> str:
    """比较书芯厚度区间与封皮允许区间（均为闭区间，端点含）。

    返回 DECISION_USABLE / DECISION_REPLACE_COVER / DECISION_MEASURE_BLOCK。
    """
    if block_min >= cover_min and block_max <= cover_max:
        return DECISION_USABLE
    # 完全不相交：书芯整体在封皮区间之上或之下（端点相接不算不相交）
    if block_min > cover_max or block_max < cover_min:
        return DECISION_REPLACE_COVER
    return DECISION_MEASURE_BLOCK
