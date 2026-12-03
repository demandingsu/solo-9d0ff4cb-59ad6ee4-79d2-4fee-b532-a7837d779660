"""封皮适配持久化层（SQLite）。

设计要点
========
1. 纸批、书册与叶段全部落盘：服务重启后仍可登记/查询。
2. 一次更正多个纸批：先在事务里逐条校验，任一区间无效则整批回滚，
   已生效数据原样保留；全部通过才在同一事务提交（原子生效）。
3. 更正期间仍可查书：写入用进程内锁串行化且持锁时间短；查询在单个
   只读事务（同一快照）内完成，同一次查询的各册必然读到同一份已生效
   的纸厚数据，不会读到半套更正。
"""
from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager
from typing import Dict, List, Optional, Sequence, Tuple

from .binding import BindingError, SegmentInput, validate_thickness_range

SCHEMA = """
CREATE TABLE IF NOT EXISTS paper_batches (
    batch_id   TEXT PRIMARY KEY,
    t_min      INTEGER NOT NULL,
    t_max      INTEGER NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS volumes (
    volume_id   TEXT PRIMARY KEY,
    last_page   INTEGER NOT NULL,
    leaves      INTEGER NOT NULL,
    cover_min   INTEGER NOT NULL,
    cover_max   INTEGER NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS volume_segments (
    volume_id  TEXT NOT NULL,
    ord        INTEGER NOT NULL,
    batch_id   TEXT NOT NULL,
    start_leaf INTEGER NOT NULL,
    end_leaf   INTEGER NOT NULL,
    PRIMARY KEY (volume_id, ord),
    FOREIGN KEY (volume_id) REFERENCES volumes(volume_id) ON DELETE CASCADE
);
"""


class Store:
    """线程安全的 SQLite 存储；默认库路径可由环境变量 BOOK_LAYOUT_DB 覆盖。"""

    def __init__(self, db_path: Optional[str] = None) -> None:
        self.db_path = db_path or os.environ.get(
            "BOOK_LAYOUT_DB", "/data/book-layout.db"
        )
        # 内存库主要供测试使用
        if self.db_path != ":memory:":
            parent = os.path.dirname(os.path.abspath(self.db_path))
            os.makedirs(parent, exist_ok=True)
        self._lock = threading.RLock()
        self._mem_conn: Optional[sqlite3.Connection] = None
        self._init_schema()

    # ------------------------------------------------------------------
    # 连接管理
    # ------------------------------------------------------------------
    def _connect(self) -> sqlite3.Connection:
        if self.db_path == ":memory:":
            # 内存库单连接共享，配合进程内锁使用
            if self._mem_conn is None:
                self._mem_conn = sqlite3.connect(
                    ":memory:", check_same_thread=False
                )
                self._mem_conn.row_factory = sqlite3.Row
            return self._mem_conn
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def _init_schema(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                if self.db_path != ":memory:":
                    conn.execute("PRAGMA journal_mode = WAL")
                    conn.execute("PRAGMA foreign_keys = ON")
                conn.executescript(SCHEMA)
                conn.commit()
            finally:
                if self.db_path != ":memory:":
                    conn.close()

    @contextmanager
    def _write_tx(self):
        """串行化写事务：任何异常都回滚，保证「一处无效、整批退回」。"""
        with self._lock:
            conn = self._connect()
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                if self.db_path != ":memory:":
                    conn.close()

    @contextmanager
    def _read_snapshot(self):
        """只读快照：同一查询内的所有 SELECT 看到同一份已生效数据。"""
        conn = self._connect()
        try:
            conn.execute("BEGIN")
            yield conn
        finally:
            conn.rollback()
            if self.db_path != ":memory:":
                conn.close()

    # ------------------------------------------------------------------
    # 纸批
    # ------------------------------------------------------------------
    def upsert_batch(self, batch_id: str, t_min: int, t_max: int) -> None:
        batch_id = batch_id.strip()
        validate_thickness_range(t_min, t_max, what=f"纸批 {batch_id} 单叶")
        with self._write_tx() as conn:
            conn.execute(
                """
                INSERT INTO paper_batches(batch_id, t_min, t_max, updated_at)
                VALUES (?, ?, ?, datetime('now'))
                ON CONFLICT(batch_id) DO UPDATE SET
                    t_min = excluded.t_min,
                    t_max = excluded.t_max,
                    updated_at = datetime('now')
                """,
                (batch_id, t_min, t_max),
            )

    def correct_batches(
        self, corrections: Sequence[Tuple[str, int, int]]
    ) -> List[dict]:
        """一次更正多个纸批。

        先做全部校验（含重复批号、未知批号、区间合法性），任一不合法即抛
        BindingError，事务回滚、原数据照旧；全部合法后统一提交并返回新状态。
        """
        if not corrections:
            raise BindingError("更正清单不能为空")
        seen: set[str] = set()
        clean: List[Tuple[str, int, int]] = []
        for batch_id, t_min, t_max in corrections:
            if not isinstance(batch_id, str) or not batch_id.strip():
                raise BindingError("存在缺少有效批号 batch_id 的更正项")
            batch_id = batch_id.strip()
            if batch_id in seen:
                raise BindingError(f"纸批 {batch_id} 在同次更正中重复出现")
            seen.add(batch_id)
            # 先跑纯数值校验（无效区间在此抛出）
            validate_thickness_range(t_min, t_max, what=f"纸批 {batch_id} 单叶")
            clean.append((batch_id, t_min, t_max))

        with self._write_tx() as conn:
            existing = {
                r["batch_id"] for r in conn.execute("SELECT batch_id FROM paper_batches")
            }
            for batch_id, _t_min, _t_max in clean:
                if batch_id not in existing:
                    raise BindingError(
                        f"纸批 {batch_id} 未登记，不能更正；请先登记纸批"
                    )
            for batch_id, t_min, t_max in clean:
                conn.execute(
                    """
                    UPDATE paper_batches
                       SET t_min = ?, t_max = ?, updated_at = datetime('now')
                     WHERE batch_id = ?
                    """,
                    (t_min, t_max, batch_id),
                )
            return [
                dict(r)
                for r in conn.execute(
                    f"SELECT batch_id, t_min, t_max, updated_at FROM paper_batches "
                    f"WHERE batch_id IN ({','.join('?' for _ in clean)}) "
                    f"ORDER BY batch_id",
                    [c[0] for c in clean],
                )
            ]

    def list_batches(self) -> List[dict]:
        with self._read_snapshot() as conn:
            return [
                dict(r)
                for r in conn.execute(
                    "SELECT batch_id, t_min, t_max, updated_at "
                    "FROM paper_batches ORDER BY batch_id"
                )
            ]

    def _batch_ranges(self, conn: sqlite3.Connection) -> Dict[str, Tuple[int, int]]:
        return {
            r["batch_id"]: (r["t_min"], r["t_max"])
            for r in conn.execute("SELECT batch_id, t_min, t_max FROM paper_batches")
        }

    # ------------------------------------------------------------------
    # 书册
    # ------------------------------------------------------------------
    def register_volume(
        self,
        volume_id: str,
        last_page: int,
        leaves: int,
        cover_min: int,
        cover_max: int,
        segments: Sequence[SegmentInput],
    ) -> dict:
        volume_id = volume_id.strip()
        validate_thickness_range(cover_min, cover_max, what=f"书册 {volume_id} 封皮允许")
        with self._write_tx() as conn:
            exists = conn.execute(
                "SELECT 1 FROM volumes WHERE volume_id = ?", (volume_id,)
            ).fetchone()
            if exists:
                raise BindingError(f"书册 {volume_id} 已登记，不能重复登记")
            known = {
                r["batch_id"] for r in conn.execute("SELECT batch_id FROM paper_batches")
            }
            for seg in segments:
                if seg.batch_id not in known:
                    raise BindingError(
                        f"叶段引用的纸批 {seg.batch_id} 未登记，请先登记纸批"
                    )
            conn.execute(
                "INSERT INTO volumes(volume_id, last_page, leaves, cover_min, cover_max) "
                "VALUES (?, ?, ?, ?, ?)",
                (volume_id, last_page, leaves, cover_min, cover_max),
            )
            conn.executemany(
                "INSERT INTO volume_segments(volume_id, ord, batch_id, start_leaf, end_leaf) "
                "VALUES (?, ?, ?, ?, ?)",
                [
                    (volume_id, i, s.batch_id, s.start_leaf, s.end_leaf)
                    for i, s in enumerate(segments, start=1)
                ],
            )
            row = conn.execute(
                "SELECT * FROM volumes WHERE volume_id = ?", (volume_id,)
            ).fetchone()
            return dict(row)

    def list_volumes(self) -> List[dict]:
        with self._read_snapshot() as conn:
            volumes = [
                dict(r)
                for r in conn.execute(
                    "SELECT volume_id, last_page, leaves, cover_min, cover_max, created_at "
                    "FROM volumes ORDER BY volume_id"
                )
            ]
            for v in volumes:
                v["segments"] = self._segments_for(conn, v["volume_id"])
            return volumes

    @staticmethod
    def _segments_for(conn: sqlite3.Connection, volume_id: str) -> List[dict]:
        return [
            dict(r)
            for r in conn.execute(
                "SELECT ord, batch_id, start_leaf, end_leaf "
                "FROM volume_segments WHERE volume_id = ? ORDER BY ord",
                (volume_id,),
            )
        ]

    # ------------------------------------------------------------------
    # 适配查询：整次查询走同一快照，各册共用同一份已生效纸厚
    # ------------------------------------------------------------------
    def query_volumes(self, volume_ids: Sequence[str]) -> List[dict]:
        ids = [v.strip() for v in volume_ids if isinstance(v, str)]
        if not ids:
            raise BindingError("查询清单不能为空")
        if len(set(ids)) != len(ids):
            raise BindingError("同次查询中存在重复书册号")
        with self._read_snapshot() as conn:
            batch_ranges = self._batch_ranges(conn)
            results: List[dict] = []
            for volume_id in ids:
                row = conn.execute(
                    "SELECT * FROM volumes WHERE volume_id = ?", (volume_id,)
                ).fetchone()
                if row is None:
                    raise BindingError(f"书册 {volume_id} 未登记")
                seg_rows = self._segments_for(conn, volume_id)
                results.append(
                    {
                        "volume_id": volume_id,
                        "last_page": row["last_page"],
                        "leaves": row["leaves"],
                        "cover_range": [row["cover_min"], row["cover_max"]],
                        "segments": seg_rows,
                        "batch_ranges": {
                            s["batch_id"]: list(batch_ranges[s["batch_id"]])
                            for s in seg_rows
                        },
                    }
                )
            return results
