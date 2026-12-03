"""封皮适配引擎与 API 自测。

覆盖：
1. 叶数折算（两页一叶、奇数末页算整叶、目录与补白计入由末页号统一体现）；
2. 连续叶段校验（无缝铺满、重叠/空隙/越界/空段/未知纸批）；
3. 书芯厚度区间求和与封皮三种判定（含端点、完全不相交、部分相交）；
4. 纸批更正原子性（一处无效整批退回，原数据照旧）、更正期间可查询、
   同次查询同一纸厚快照、多册共用纸批；
5. SQLite 落盘后重开仍可查询（模拟重启）。
"""
from __future__ import annotations

import os
import threading

import pytest

from app.binding import (
    DECISION_MEASURE_BLOCK,
    DECISION_REPLACE_COVER,
    DECISION_USABLE,
    BindingError,
    SegmentInput,
    block_thickness_range,
    cover_decision,
    leaf_count,
    normalize_segments,
)
from app.storage import Store


# ---------------------------------------------------------------------------
# 叶数折算
# ---------------------------------------------------------------------------

def test_leaf_count_two_pages_per_leaf():
    assert leaf_count(2) == 1
    assert leaf_count(4) == 2
    assert leaf_count(10) == 5
    assert leaf_count(128) == 64


def test_leaf_count_odd_last_page_counts_whole_leaf():
    # 末页为奇数：最后一叶只有一面也算一整叶
    assert leaf_count(1) == 1
    assert leaf_count(3) == 2
    assert leaf_count(5) == 3
    assert leaf_count(127) == 64


def test_leaf_count_rejects_non_positive():
    with pytest.raises(BindingError):
        leaf_count(0)
    with pytest.raises(BindingError):
        leaf_count(-6)
    with pytest.raises(BindingError):
        leaf_count(True)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 叶段归一化
# ---------------------------------------------------------------------------

def seg(*rows):
    return [
        {"batch_id": b, "start_leaf": s, "end_leaf": e} for b, s, e in rows
    ]


def test_segments_must_cover_every_leaf_exactly_once():
    out = normalize_segments(seg(("A", 1, 3), ("B", 4, 6), ("A", 7, 7)), 7)
    assert out == [
        SegmentInput("A", 1, 3),
        SegmentInput("B", 4, 6),
        SegmentInput("A", 7, 7),
    ]
    # 同一纸批可在一册里出现多段，每叶仍恰好归一批
    assert sum(s.end_leaf - s.start_leaf + 1 for s in out) == 7


def test_segments_gap_overlap_and_out_of_range_rejected():
    with pytest.raises(BindingError, match="未分配"):
        normalize_segments(seg(("A", 1, 2), ("B", 4, 5)), 5)
    with pytest.raises(BindingError, match="重叠"):
        normalize_segments(seg(("A", 1, 3), ("B", 3, 4)), 4)
    with pytest.raises(BindingError, match="铺到第"):
        normalize_segments(seg(("A", 1, 3)), 4)
    with pytest.raises(BindingError, match="至少需要一个叶段"):
        normalize_segments([], 4)
    with pytest.raises(BindingError, match="起始叶号"):
        normalize_segments(seg(("A", 3, 2)), 2)
    with pytest.raises(BindingError, match="纸批号"):
        normalize_segments([{"batch_id": "  ", "start_leaf": 1, "end_leaf": 1}], 1)


# ---------------------------------------------------------------------------
# 厚度区间与判定
# ---------------------------------------------------------------------------

def test_block_thickness_sums_segment_contributions():
    # A 批 3 叶 × [90,110]；B 批 2 叶 × [120,130]
    segs = [SegmentInput("A", 1, 3), SegmentInput("B", 4, 5)]
    lo, hi = block_thickness_range(segs, {"A": (90, 110), "B": (120, 130)})
    assert (lo, hi) == (3 * 90 + 2 * 120, 3 * 110 + 2 * 130)  # (510, 590)


def test_block_thickness_unknown_batch_rejected():
    with pytest.raises(BindingError, match="未登记"):
        block_thickness_range([SegmentInput("X", 1, 1)], {})


def test_cover_decision_contained_is_usable_with_endpoints():
    # 完全落在内部
    assert cover_decision(100, 200, 90, 210) == DECISION_USABLE
    # 端点恰好重合也算包含（区间含端点）
    assert cover_decision(90, 210, 90, 210) == DECISION_USABLE
    assert cover_decision(90, 200, 90, 200) == DECISION_USABLE


def test_cover_decision_disjoint_replaces_cover_but_touching_does_not():
    # 完全不相交：整体偏高/偏低
    assert cover_decision(300, 320, 100, 200) == DECISION_REPLACE_COVER
    assert cover_decision(40, 90, 100, 200) == DECISION_REPLACE_COVER
    # 仅端点相接（90==90、200==200）不是完全不相交 -> 先量书芯
    assert cover_decision(90, 150, 150, 200) == DECISION_MEASURE_BLOCK
    assert cover_decision(200, 220, 100, 200) == DECISION_MEASURE_BLOCK


def test_cover_decision_partial_overlap_measures_block():
    assert cover_decision(150, 260, 100, 200) == DECISION_MEASURE_BLOCK
    assert cover_decision(80, 120, 100, 200) == DECISION_MEASURE_BLOCK
    # 封皮区间被书芯区间包住也是部分相交
    assert cover_decision(80, 220, 100, 200) == DECISION_MEASURE_BLOCK


def test_validate_thickness_range_rules():
    from app.binding import validate_thickness_range
    validate_thickness_range(1, 1, what="测试")  # 单点区间合法
    with pytest.raises(BindingError, match="大于上限"):
        validate_thickness_range(11, 10, what="测试")
    with pytest.raises(BindingError):
        validate_thickness_range(0, 10, what="测试")
    with pytest.raises(BindingError):
        validate_thickness_range(True, 10, what="测试")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 存储层：更正原子性、快照查询、重启恢复
# ---------------------------------------------------------------------------

@pytest.fixture()
def store(tmp_path):
    return Store(str(tmp_path / "test.db"))


def _seed(store: Store):
    store.upsert_batch("A", 100, 120)
    store.upsert_batch("B", 200, 240)
    store.upsert_batch("C", 50, 80)


def test_correction_atomic_rollback_keeps_old_data(store):
    _seed(store)
    # 第二项区间无效 -> 整批退回
    with pytest.raises(BindingError, match="大于上限"):
        store.correct_batches([("A", 105, 125), ("B", 300, 250)])
    rows = {r["batch_id"]: (r["t_min"], r["t_max"]) for r in store.list_batches()}
    assert rows == {"A": (100, 120), "B": (200, 240), "C": (50, 80)}


def test_correction_rejects_unknown_duplicate_and_empty(store):
    _seed(store)
    with pytest.raises(BindingError, match="未登记"):
        store.correct_batches([("A", 90, 110), ("Z", 1, 2)])
    with pytest.raises(BindingError, match="重复"):
        store.correct_batches([("A", 90, 110), ("A", 95, 115)])
    with pytest.raises(BindingError):
        store.correct_batches([])
    # 全部退回
    assert {r["batch_id"]: (r["t_min"], r["t_max"]) for r in store.list_batches()} == {
        "A": (100, 120), "B": (200, 240), "C": (50, 80),
    }


def test_correction_applies_together_when_all_valid(store):
    _seed(store)
    store.correct_batches([("A", 108, 128), ("C", 55, 85)])
    rows = {r["batch_id"]: (r["t_min"], r["t_max"]) for r in store.list_batches()}
    assert rows["A"] == (108, 128)
    assert rows["C"] == (55, 85)
    assert rows["B"] == (200, 240)  # 未涉及的纸批不变


def test_queries_allowed_during_correction_and_share_snapshot(store):
    """写锁只在短事务内持有；并发查询始终读到已生效的完整一套数据。"""
    _seed(store)
    segs = normalize_segments(seg(("A", 1, 2), ("B", 3, 4)), 4)
    store.register_volume("V1", 8, 4, 1000, 2000, segs)

    observed: list[tuple[int, int]] = []
    errors: list[Exception] = []

    def reader():
        try:
            for _ in range(30):
                rows = store.query_volumes(["V1"])
                br = rows[0]["batch_ranges"]
                observed.append((br["A"][0], br["B"][0]))
        except Exception as exc:  # pragma: no cover - 并发期间不应出错
            errors.append(exc)

    t = threading.Thread(target=reader)
    t.start()
    # 更正与查询交错进行
    for i in range(5):
        store.correct_batches([("A", 100 + i, 120 + i), ("B", 200 + i, 240 + i)])
    t.join()
    assert not errors
    # 每次查询看到的 A、B 必须来自同一套已生效数据（同批偏移量一致）
    for a_min, b_min in observed:
        assert (b_min - a_min) == 100


def test_persistence_survives_reopen(tmp_path):
    db = str(tmp_path / "persist.db")
    s1 = Store(db)
    s1.upsert_batch("A", 100, 120)
    segs = normalize_segments(seg(("A", 1, 3)), 3)
    s1.register_volume("V1", 6, 3, 200, 400, segs)
    del s1
    # 模拟重启：重新打开同一库文件，数据仍在且可查
    s2 = Store(db)
    rows = s2.query_volumes(["V1"])
    assert rows[0]["leaves"] == 3
    assert rows[0]["batch_ranges"] == {"A": [100, 120]}


def test_register_volume_rejects_unknown_batch_bad_cover_and_duplicate(store):
    _seed(store)
    segs = normalize_segments(seg(("A", 1, 1)), 1)
    with pytest.raises(BindingError, match="未登记"):
        store.register_volume("V1", 2, 1, 100, 200,
                              [SegmentInput("Z", 1, 1)])
    with pytest.raises(BindingError, match="封皮"):
        store.register_volume("V1", 2, 1, 300, 200, segs)
    store.register_volume("V1", 2, 1, 100, 200, segs)
    with pytest.raises(BindingError, match="已登记"):
        store.register_volume("V1", 2, 1, 100, 200, segs)


# ---------------------------------------------------------------------------
# API 层（TestClient + 内存库）
# ---------------------------------------------------------------------------

@pytest.fixture()
def client(monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app

    monkeypatch.setenv("BOOK_LAYOUT_DB", ":memory:")
    app.state.store = Store(":memory:")
    with TestClient(app) as c:
        yield c


def _register_batch(client, bid, lo, hi):
    r = client.post("/paper-batches", json={
        "batch_id": bid, "leaf_thickness_min": lo, "leaf_thickness_max": hi,
    })
    assert r.status_code == 200, r.text


def test_api_full_flow_decisions_and_shared_batches(client):
    # 两纸批；V1、V2 共用 A 批
    _register_batch(client, "A", 100, 120)
    _register_batch(client, "B", 200, 240)

    # V1：末页 8 -> 4 叶，A 批 1–3 叶 + B 批第 4 叶
    # 厚度 = [3*100+200, 3*120+240] = [500, 600]
    r = client.post("/volumes", json={
        "volume_id": "V1", "last_page": 8,
        "cover_thickness_min": 400, "cover_thickness_max": 700,
        "segments": [
            {"batch_id": "A", "start_leaf": 1, "end_leaf": 3},
            {"batch_id": "B", "start_leaf": 4, "end_leaf": 4},
        ],
    })
    assert r.status_code == 200 and r.json()["leaves"] == 4

    # V2：末页 7（奇数）-> 4 叶，全用 A 批；厚度 [400, 480]
    r = client.post("/volumes", json={
        "volume_id": "V2", "last_page": 7,
        "cover_thickness_min": 500, "cover_thickness_max": 600,
        "segments": [{"batch_id": "A", "start_leaf": 1, "end_leaf": 4}],
    })
    assert r.status_code == 200 and r.json()["leaves"] == 4

    # 一次查多册：V1 可用；V2 整体低于封皮区间 -> 更换封皮
    r = client.post("/cover-fit/query", json={"volume_ids": ["V1", "V2"]})
    assert r.status_code == 200
    data = {d["volume_id"]: d for d in r.json()}
    assert data["V1"]["block_thickness_min"] == 500
    assert data["V1"]["block_thickness_max"] == 600
    assert data["V1"]["decision"] == DECISION_USABLE
    assert data["V2"]["block_thickness_min"] == 400
    assert data["V2"]["block_thickness_max"] == 480
    assert data["V2"]["decision"] == DECISION_REPLACE_COVER


def test_api_partial_overlap_measures_and_endpoint_touch(client):
    _register_batch(client, "A", 100, 120)
    # 1 叶厚度 [100,120]，封皮 [120,130]：仅端点 120 相接 -> 先量书芯
    client.post("/volumes", json={
        "volume_id": "V3", "last_page": 1,
        "cover_thickness_min": 120, "cover_thickness_max": 130,
        "segments": [{"batch_id": "A", "start_leaf": 1, "end_leaf": 1}],
    })
    r = client.post("/cover-fit/query", json={"volume_ids": ["V3"]})
    assert r.json()[0]["decision"] == DECISION_MEASURE_BLOCK


def test_api_correction_changes_decision_for_both_volumes(client):
    _register_batch(client, "A", 100, 120)
    # V4：2 叶 A 批 -> [200,240]；封皮 [210,300]：部分相交 -> 先量书芯
    client.post("/volumes", json={
        "volume_id": "V4", "last_page": 4,
        "cover_thickness_min": 210, "cover_thickness_max": 300,
        "segments": [{"batch_id": "A", "start_leaf": 1, "end_leaf": 2}],
    })
    before = client.post("/cover-fit/query", json={"volume_ids": ["V4"]}).json()[0]
    assert before["decision"] == DECISION_MEASURE_BLOCK

    # 有效更正：A 批升到 [110,130] -> 书芯 [220,260] 完全落入 [210,300] -> 可用
    r = client.put("/paper-batches/corrections", json={"corrections": [
        {"batch_id": "A", "leaf_thickness_min": 110, "leaf_thickness_max": 130},
    ]})
    assert r.status_code == 200
    after = client.post("/cover-fit/query", json={"volume_ids": ["V4"]}).json()[0]
    assert (after["block_thickness_min"], after["block_thickness_max"]) == (220, 260)
    assert after["decision"] == DECISION_USABLE


def test_api_bad_correction_returns_400_and_keeps_data(client):
    _register_batch(client, "A", 100, 120)
    _register_batch(client, "B", 200, 240)
    r = client.put("/paper-batches/corrections", json={"corrections": [
        {"batch_id": "A", "leaf_thickness_min": 105, "leaf_thickness_max": 125},
        {"batch_id": "B", "leaf_thickness_min": 300, "leaf_thickness_max": 250},
    ]})
    assert r.status_code == 400 and "大于上限" in r.json()["error"]
    # 原数据照旧（连第一项也未生效）
    rows = {x["batch_id"]: (x["leaf_thickness_min"], x["leaf_thickness_max"])
            for x in client.get("/paper-batches").json()}
    assert rows == {"A": (100, 120), "B": (200, 240)}


def test_api_register_validation_errors(client):
    _register_batch(client, "A", 100, 120)
    # 叶段有空隙
    r = client.post("/volumes", json={
        "volume_id": "V5", "last_page": 6,
        "cover_thickness_min": 100, "cover_thickness_max": 500,
        "segments": [
            {"batch_id": "A", "start_leaf": 1, "end_leaf": 1},
            {"batch_id": "A", "start_leaf": 3, "end_leaf": 3},
        ],
    })
    assert r.status_code == 400 and "未分配" in r.json()["error"]
    # 引用未知纸批
    r = client.post("/volumes", json={
        "volume_id": "V6", "last_page": 2,
        "cover_thickness_min": 100, "cover_thickness_max": 500,
        "segments": [{"batch_id": "Z", "start_leaf": 1, "end_leaf": 1}],
    })
    assert r.status_code == 400 and "未登记" in r.json()["error"]


def test_api_query_unknown_and_duplicate_volume(client):
    _register_batch(client, "A", 100, 120)
    r = client.post("/cover-fit/query", json={"volume_ids": ["NOPE"]})
    assert r.status_code == 400 and "未登记" in r.json()["error"]
    r = client.post("/cover-fit/query", json={"volume_ids": ["V1", "V1"]})
    assert r.status_code == 400 and "重复" in r.json()["error"]


def test_api_batch_endpoint_validation(client):
    r = client.post("/paper-batches", json={
        "batch_id": "A", "leaf_thickness_min": 120, "leaf_thickness_max": 100,
    })
    assert r.status_code == 400
    r = client.post("/paper-batches", json={
        "batch_id": "A", "leaf_thickness_min": 0, "leaf_thickness_max": 100,
    })
    assert r.status_code == 422  # pydantic 字段约束
