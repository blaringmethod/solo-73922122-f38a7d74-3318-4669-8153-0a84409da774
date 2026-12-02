"""业务操作：建条、推进、遮屏、恢复、更正（含幂等回单）、查询与演示种子。

所有写操作通过 ``write_tx`` 串行化并在单个 SQLite 事务内完成；
更正时“新版本 + 回单 + 回单区间 + 操作日志”一起提交。
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from uuid import uuid4

from fastapi import HTTPException

from . import timeline
from .db import WRITE_LOCK, connect, init_schema
from .schemas import CorrectionRequest, CueCreate


@contextmanager
def write_tx():
    """串行化写事务：进程锁 + BEGIN IMMEDIATE，异常回滚，结束关闭连接。"""
    with WRITE_LOCK:
        conn = connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def _state(conn: sqlite3.Connection) -> sqlite3.Row:
    return conn.execute("SELECT * FROM runtime_state WHERE id = 1").fetchone()


def _cue_out(conn: sqlite3.Connection, cue: sqlite3.Row) -> dict:
    versions = [
        {
            "version_no": v["version_no"],
            "text": v["text"],
            "correction_no": v["correction_no"],
            "seq": v["seq"],
            "created_at": v["created_at"],
        }
        for v in conn.execute(
            "SELECT version_no, text, correction_no, seq, created_at "
            "FROM cue_version WHERE cue_id = ? ORDER BY version_no",
            (cue["id"],),
        ).fetchall()
    ]
    current = versions[-1]
    return {
        "cue_no": cue["cue_no"],
        "text": cue["text"],
        "start_ms": cue["start_ms"],
        "end_ms": cue["end_ms"],
        "current_version_no": current["version_no"],
        "current_text": current["text"],
        "versions": versions,
    }


def list_cues() -> list[dict]:
    conn = connect()
    try:
        cues = conn.execute("SELECT * FROM cue ORDER BY start_ms, id").fetchall()
        return [_cue_out(conn, c) for c in cues]
    finally:
        conn.close()


def get_cue(cue_no: str) -> dict:
    conn = connect()
    try:
        cue = conn.execute("SELECT * FROM cue WHERE cue_no = ?", (cue_no,)).fetchone()
        if cue is None:
            raise HTTPException(status_code=404, detail=f"字幕编号不存在: {cue_no}")
        return _cue_out(conn, cue)
    finally:
        conn.close()


def create_cue(req: CueCreate) -> dict:
    with write_tx() as conn:
        cue_no = (req.cue_no or "").strip()
        if not cue_no:
            count = conn.execute("SELECT COUNT(*) AS c FROM cue").fetchone()["c"]
            cue_no = f"C{count + 1}"
            while conn.execute(
                "SELECT 1 FROM cue WHERE cue_no = ?", (cue_no,)
            ).fetchone():
                cue_no = f"C-{uuid4().hex[:8]}"
        elif conn.execute("SELECT 1 FROM cue WHERE cue_no = ?", (cue_no,)).fetchone():
            raise HTTPException(status_code=409, detail=f"字幕编号已存在: {cue_no}")

        overlap = conn.execute(
            "SELECT cue_no, start_ms, end_ms FROM cue "
            "WHERE start_ms < ? AND end_ms > ? LIMIT 1",
            (req.end_ms, req.start_ms),
        ).fetchone()
        if overlap is not None:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"区间与字幕 {overlap['cue_no']} "
                    f"[{overlap['start_ms']}, {overlap['end_ms']}) 重叠；"
                    "各条字幕区间必须互不重叠"
                ),
            )

        state = _state(conn)
        seq = conn.execute(
            "INSERT INTO op_event (kind, clock_ms, detail) VALUES ('cue_create', ?, ?)",
            (
                state["clock_ms"],
                json.dumps(
                    {
                        "cue_no": cue_no,
                        "text": req.text,
                        "start_ms": req.start_ms,
                        "end_ms": req.end_ms,
                    },
                    ensure_ascii=False,
                ),
            ),
        ).lastrowid

        cue_id = conn.execute(
            "INSERT INTO cue (cue_no, text, start_ms, end_ms, created_seq) "
            "VALUES (?, ?, ?, ?, ?)",
            (cue_no, req.text, req.start_ms, req.end_ms, seq),
        ).lastrowid
        conn.execute(
            "INSERT INTO cue_version (cue_id, version_no, text, correction_no, seq) "
            "VALUES (?, 0, ?, NULL, ?)",
            (cue_id, req.text, seq),
        )
        conn.execute(
            "UPDATE runtime_state SET updated_seq = ? WHERE id = 1", (seq,)
        )

        cue = conn.execute("SELECT * FROM cue WHERE id = ?", (cue_id,)).fetchone()
        return _cue_out(conn, cue)


def _crossed_cues(
    conn: sqlite3.Connection, old_ms: int, new_ms: int, masked: bool
) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM cue WHERE start_ms < ? AND end_ms > ? ORDER BY start_ms",
        (new_ms, old_ms),
    ).fetchall()
    result = []
    for cue in rows:
        version = conn.execute(
            "SELECT version_no, text FROM cue_version WHERE cue_id = ? "
            "ORDER BY version_no DESC LIMIT 1",
            (cue["id"],),
        ).fetchone()
        result.append(
            {
                "cue_no": cue["cue_no"],
                "start_ms": cue["start_ms"],
                "end_ms": cue["end_ms"],
                "overlap_start_ms": max(old_ms, cue["start_ms"]),
                "overlap_end_ms": min(new_ms, cue["end_ms"]),
                "version_no": version["version_no"],
                "text": version["text"],
                "visible": not masked,
            }
        )
    return result


def advance_clock(to_ms: int) -> dict:
    with write_tx() as conn:
        state = _state(conn)
        old_ms = int(state["clock_ms"])
        if to_ms < old_ms:
            raise HTTPException(
                status_code=400,
                detail=f"播出时钟只能从 0 向前推进：当前 {old_ms}ms，收到 {to_ms}ms",
            )

        if to_ms == old_ms:
            return {
                "clock_ms": old_ms,
                "previous_clock_ms": old_ms,
                "advanced_ms": 0,
                "masked": bool(state["masked"]),
                "crossed": [],
            }

        seq = conn.execute(
            "INSERT INTO op_event (kind, clock_ms, detail) VALUES ('advance', ?, ?)",
            (
                to_ms,
                json.dumps({"from_ms": old_ms, "to_ms": to_ms}, ensure_ascii=False),
            ),
        ).lastrowid
        conn.execute(
            "UPDATE runtime_state SET clock_ms = ?, updated_seq = ? WHERE id = 1",
            (to_ms, seq),
        )
        crossed = _crossed_cues(conn, old_ms, to_ms, bool(state["masked"]))
        return {
            "clock_ms": to_ms,
            "previous_clock_ms": old_ms,
            "advanced_ms": to_ms - old_ms,
            "masked": bool(state["masked"]),
            "crossed": crossed,
        }


def mask_screen() -> dict:
    with write_tx() as conn:
        state = _state(conn)
        clock = int(state["clock_ms"])
        if bool(state["masked"]):
            open_mask = conn.execute(
                "SELECT start_ms FROM mask_interval WHERE end_ms IS NULL "
                "ORDER BY id DESC LIMIT 1"
            ).fetchone()
            return {
                "action": "already_masked",
                "changed": False,
                "clock_ms": clock,
                "masked": True,
                "mask_start_ms": open_mask["start_ms"] if open_mask else clock,
            }

        seq = conn.execute(
            "INSERT INTO op_event (kind, clock_ms, detail) VALUES ('mask', ?, '{}')",
            (clock,),
        ).lastrowid
        conn.execute(
            "INSERT INTO mask_interval (start_seq, start_ms) VALUES (?, ?)",
            (seq, clock),
        )
        conn.execute(
            "UPDATE runtime_state SET masked = 1, updated_seq = ? WHERE id = 1",
            (seq,),
        )
        return {
            "action": "mask",
            "changed": True,
            "clock_ms": clock,
            "masked": True,
            "mask_start_ms": clock,
        }


def recover_screen() -> dict:
    with write_tx() as conn:
        state = _state(conn)
        clock = int(state["clock_ms"])
        if not bool(state["masked"]):
            return {
                "action": "already_visible",
                "changed": False,
                "clock_ms": clock,
                "masked": False,
                "mask_end_ms": None,
                "screen": {
                    "clock_ms": clock,
                    "masked": False,
                    "cue": timeline.current_screen(conn, clock, False),
                },
            }

        seq = conn.execute(
            "INSERT INTO op_event (kind, clock_ms, detail) VALUES ('recover', ?, '{}')",
            (clock,),
        ).lastrowid
        conn.execute(
            "UPDATE mask_interval SET end_ms = ?, end_seq = ? WHERE end_ms IS NULL",
            (clock, seq),
        )
        conn.execute(
            "UPDATE runtime_state SET masked = 0, updated_seq = ? WHERE id = 1",
            (seq,),
        )
        screen_cue = timeline.current_screen(conn, clock, False)
        return {
            "action": "recover",
            "changed": True,
            "clock_ms": clock,
            "masked": False,
            "mask_end_ms": clock,
            "screen": {"clock_ms": clock, "masked": False, "cue": screen_cue},
        }


def _find_cue_or_404(conn: sqlite3.Connection, cue_no: str) -> sqlite3.Row:
    cue = conn.execute("SELECT * FROM cue WHERE cue_no = ?", (cue_no,)).fetchone()
    if cue is None:
        raise HTTPException(
            status_code=404, detail=f"字幕编号不存在: {cue_no}"
        )
    return cue


def _ticket_out(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    """勘误单视图：open 时给已核区间快照，issued 时附最终回单号。"""
    checked = json.loads(row["checked_intervals"])
    out = {
        "correction_no": row["correction_no"],
        "cue_no": row["cue_no"],
        "new_text": row["new_text"],
        "status": row["status"],
        "anchored_version_no": int(row["anchored_version_no"]),
        "anchored_text": row["anchored_text"],
        "check_clock_ms": int(row["check_clock_ms"]),
        "checked_intervals": checked,
        "checked_total_ms": int(row["checked_total_ms"]),
        "issued_correction_no": row["issued_correction_no"],
        "created_at": row["created_at"],
        "issued_at": row["issued_at"],
    }
    if row["status"] == "issued":
        corr = conn.execute(
            "SELECT replaced_version_no, replaced_text, new_version_no, "
            "clock_ms, masked, total_displayed_ms, response_json "
            "FROM correction WHERE correction_no = ?",
            (row["correction_no"],),
        ).fetchone()
        if corr is not None:
            receipt = json.loads(corr["response_json"])
            out.update(
                {
                    "replaced_version_no": int(corr["replaced_version_no"]),
                    "replaced_text": corr["replaced_text"],
                    "new_version_no": int(corr["new_version_no"]),
                    "displayed_intervals": receipt["displayed_intervals"],
                    "displayed_total_ms": int(corr["total_displayed_ms"]),
                    "clock_ms_at_issue": int(corr["clock_ms"]),
                    "masked_at_issue": bool(corr["masked"]),
                }
            )
    return out


def _commit_correction(
    conn: sqlite3.Connection,
    *,
    correction_no: str,
    cue: sqlite3.Row,
    replaced: sqlite3.Row,
    new_text: str,
    intervals: list[dict],
) -> dict:
    """在当前事务内原子落库“改词 + 回单”，并返回回单。

    更正事件、新版本、回单主表、回单区间、运行态水位在同一事务提交；
    任一步失败整体回滚——写入失败时改词与回单都不落库。
    """
    state = _state(conn)
    clock = int(state["clock_ms"])
    new_version_no = int(replaced["version_no"]) + 1

    seq = conn.execute(
        "INSERT INTO op_event (kind, clock_ms, detail) VALUES ('correct', ?, ?)",
        (
            clock,
            json.dumps(
                {
                    "cue_no": cue["cue_no"],
                    "cue_id": cue["id"],
                    "correction_no": correction_no,
                    "replaced_version_no": replaced["version_no"],
                    "new_version_no": new_version_no,
                    "new_text": new_text,
                },
                ensure_ascii=False,
            ),
        ),
    ).lastrowid

    total_ms = sum(i["end_ms"] - i["start_ms"] for i in intervals)
    receipt = {
        "correction_no": correction_no,
        "cue_no": cue["cue_no"],
        "cue_id": cue["id"],
        "replaced_version_no": int(replaced["version_no"]),
        "replaced_text": replaced["text"],
        "new_version_no": new_version_no,
        "new_text": new_text,
        "clock_ms_at_correction": clock,
        "masked_at_correction": bool(state["masked"]),
        "displayed_intervals": intervals,
        "displayed_total_ms": total_ms,
        "replayed": False,
    }

    conn.execute(
        """
        INSERT INTO correction (
            correction_no, cue_no, cue_id, new_text,
            replaced_version_no, replaced_text, new_version_no,
            seq, clock_ms, masked, total_displayed_ms, response_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            correction_no,
            cue["cue_no"],
            cue["id"],
            new_text,
            int(replaced["version_no"]),
            replaced["text"],
            new_version_no,
            seq,
            clock,
            1 if state["masked"] else 0,
            total_ms,
            json.dumps(receipt, ensure_ascii=False),
        ),
    )
    for ordinal, iv in enumerate(intervals):
        conn.execute(
            "INSERT INTO receipt_interval (correction_no, ordinal, start_ms, end_ms) "
            "VALUES (?, ?, ?, ?)",
            (correction_no, ordinal, iv["start_ms"], iv["end_ms"]),
        )
    conn.execute(
        "INSERT INTO cue_version (cue_id, version_no, text, correction_no, seq) "
        "VALUES (?, ?, ?, ?, ?)",
        (cue["id"], new_version_no, new_text, correction_no, seq),
    )
    conn.execute(
        "UPDATE runtime_state SET updated_seq = ? WHERE id = 1", (seq,)
    )
    return receipt


def _latest_version(
    conn: sqlite3.Connection, cue_id: int
) -> sqlite3.Row:
    return conn.execute(
        "SELECT * FROM cue_version WHERE cue_id = ? ORDER BY version_no DESC LIMIT 1",
        (cue_id,),
    ).fetchone()


def create_correction(req: CorrectionRequest) -> dict:
    """一次性勘误（原 /api/corrections 语义，回单格式不变）。

    区间计算已换成范围引擎：只读该句版本窗口、字幕区间与遮屏行，
    不再逐次推进重放、不扫其他字幕历史。
    """
    correction_no = req.correction_no.strip()
    cue_no = req.cue_no.strip()
    new_text = req.new_text

    with write_tx() as conn:
        existing = conn.execute(
            "SELECT * FROM correction WHERE correction_no = ?", (correction_no,)
        ).fetchone()
        if existing is not None:
            # 幂等：同一更正号重报“原请求” → 原回单；内容不一致 → 409。
            if existing["cue_no"] != cue_no or existing["new_text"] != new_text:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"更正号 {correction_no} 已用于另一请求"
                        f"（原目标 {existing['cue_no']} / 原文本 "
                        f"{existing['new_text']!r}）；更正号不可复用"
                    ),
                )
            receipt = json.loads(existing["response_json"])
            receipt["replayed"] = True
            return receipt

        ticket = conn.execute(
            "SELECT * FROM correction_ticket WHERE correction_no = ?",
            (correction_no,),
        ).fetchone()
        if ticket is not None:
            # 同号已开单：改词通道与开单通道共用号段，避免绕过签发流程。
            raise HTTPException(
                status_code=409,
                detail=(
                    f"更正号 {correction_no} 已开勘误单（状态 {ticket['status']}）；"
                    "请用签发接口 POST /api/corrections/tickets/{no}/issue 完成"
                ),
            )

        cue = _find_cue_or_404(conn, cue_no)
        replaced = _latest_version(conn, cue["id"])
        intervals = timeline.displayed_intervals_for_version(
            conn, cue_no, int(replaced["version_no"])
        )
        return _commit_correction(
            conn,
            correction_no=correction_no,
            cue=cue,
            replaced=replaced,
            new_text=new_text,
            intervals=intervals,
        )


def open_correction_ticket(req: CorrectionRequest) -> dict:
    """开单（核对阶段）：只核这句被替换版本“可能上屏”的时段并冻结快照。

    不写 ``op_event``、不产生新版本——核对期间控场的推进 / 遮屏 / 恢复照常落库；
    已核区间以开单时钟为水位整体冻结，供签发时沿用或增量续核。
    """
    correction_no = req.correction_no.strip()
    cue_no = req.cue_no.strip()
    new_text = req.new_text

    with write_tx() as conn:
        corr = conn.execute(
            "SELECT 1 FROM correction WHERE correction_no = ?", (correction_no,)
        ).fetchone()
        if corr is not None:
            raise HTTPException(
                status_code=409,
                detail=f"更正号 {correction_no} 已签发为更正回单，不能再开单",
            )
        existing_ticket = conn.execute(
            "SELECT * FROM correction_ticket WHERE correction_no = ?",
            (correction_no,),
        ).fetchone()
        if existing_ticket is not None:
            if (
                existing_ticket["cue_no"] != cue_no
                or existing_ticket["new_text"] != new_text
            ):
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"勘误单号 {correction_no} 已存在且请求内容不同；"
                        "单号不可复用"
                    ),
                )
            return _ticket_out(conn, existing_ticket)  # 同号同内容重开 → 原单快照

        cue = _find_cue_or_404(conn, cue_no)
        anchored = _latest_version(conn, cue["id"])
        state = _state(conn)
        clock = int(state["clock_ms"])
        check_seq = int(state["updated_seq"])

        # 范围引擎：只核该句当前版本截至开单时钟的实显区间。
        checked = timeline.displayed_intervals_for_version(
            conn, cue_no, int(anchored["version_no"]), until_clock=clock
        )
        checked_total = sum(i["end_ms"] - i["start_ms"] for i in checked)

        conn.execute(
            """
            INSERT INTO correction_ticket (
                correction_no, cue_no, new_text, status, cue_id,
                anchored_version_no, anchored_text,
                check_clock_ms, check_seq, checked_intervals, checked_total_ms
            ) VALUES (?, ?, ?, 'open', ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                correction_no,
                cue_no,
                new_text,
                cue["id"],
                int(anchored["version_no"]),
                anchored["text"],
                clock,
                check_seq,
                json.dumps(checked, ensure_ascii=False),
                checked_total,
            ),
        )
        row = conn.execute(
            "SELECT * FROM correction_ticket WHERE correction_no = ?",
            (correction_no,),
        ).fetchone()
        return _ticket_out(conn, row)


def issue_correction_ticket(correction_no: str) -> dict:
    """签发：纳入核对期间新增的实显区间，改词与回单同事务生效。

    * 期间只有推进 / 遮屏 / 恢复（同句无新版）：开单已核区间直接沿用，
      仅增量核对 ``[开单时钟, 签发时钟)`` 后合并。
    * 同句有另一张单先落库（锚定版本已不是当前版本）：按签发时实际被替换
      的当前版本重算完整区间开单。
    * 同号重复签发：原样返回落库回单（``replayed=true``）。
    """
    correction_no = correction_no.strip()
    with write_tx() as conn:
        ticket = conn.execute(
            "SELECT * FROM correction_ticket WHERE correction_no = ?",
            (correction_no,),
        ).fetchone()
        if ticket is None:
            raise HTTPException(
                status_code=404,
                detail=f"勘误单不存在: {correction_no}（请先 POST /api/corrections/tickets 开单）",
            )
        if ticket["status"] == "issued":
            row = conn.execute(
                "SELECT response_json FROM correction WHERE correction_no = ?",
                (correction_no,),
            ).fetchone()
            receipt = json.loads(row["response_json"])
            receipt["replayed"] = True
            return receipt

        cue = _find_cue_or_404(conn, ticket["cue_no"])
        current = _latest_version(conn, cue["id"])
        anchored_no = int(ticket["anchored_version_no"])
        check_clock = int(ticket["check_clock_ms"])
        checked = json.loads(ticket["checked_intervals"])

        if int(current["version_no"]) == anchored_no:
            # 期间没有同句改词：已核区间沿用，只补开单之后的新增实显区间。
            added = timeline.displayed_intervals_for_version(
                conn,
                ticket["cue_no"],
                anchored_no,
                since_clock=check_clock,
            )
            intervals = timeline.merge_intervals(
                [(i["start_ms"], i["end_ms"]) for i in checked]
                + [(i["start_ms"], i["end_ms"]) for i in added]
            )
            replaced = current
        else:
            # 同句另一张单先落库：按签发时实际被替换的版本（当前最新版）开单，
            # 该版本的生效起点本身就晚于开单时刻，全量区间即核对期间的实显。
            replaced = current
            intervals = timeline.displayed_intervals_for_version(
                conn, ticket["cue_no"], int(current["version_no"])
            )

        receipt = _commit_correction(
            conn,
            correction_no=correction_no,
            cue=cue,
            replaced=replaced,
            new_text=ticket["new_text"],
            intervals=intervals,
        )
        conn.execute(
            "UPDATE correction_ticket "
            "SET status = 'issued', issued_correction_no = ?, "
            "issued_at = datetime('now','localtime') "
            "WHERE correction_no = ?",
            (correction_no, correction_no),
        )
        return receipt


def get_correction_ticket(correction_no: str) -> dict:
    conn = connect()
    try:
        row = conn.execute(
            "SELECT * FROM correction_ticket WHERE correction_no = ?",
            (correction_no,),
        ).fetchone()
        if row is None:
            raise HTTPException(
                status_code=404, detail=f"勘误单不存在: {correction_no}"
            )
        return _ticket_out(conn, row)
    finally:
        conn.close()


def list_correction_tickets() -> list[dict]:
    conn = connect()
    try:
        rows = conn.execute(
            "SELECT * FROM correction_ticket ORDER BY rowid"
        ).fetchall()
        return [_ticket_out(conn, r) for r in rows]
    finally:
        conn.close()


def get_correction(correction_no: str) -> dict:
    conn = connect()
    try:
        row = conn.execute(
            "SELECT response_json FROM correction WHERE correction_no = ?",
            (correction_no,),
        ).fetchone()
        if row is None:
            raise HTTPException(
                status_code=404, detail=f"更正号不存在: {correction_no}"
            )
        return json.loads(row["response_json"])
    finally:
        conn.close()


def list_corrections() -> list[dict]:
    conn = connect()
    try:
        rows = conn.execute(
            "SELECT response_json FROM correction ORDER BY seq, rowid"
        ).fetchall()
        return [json.loads(r["response_json"]) for r in rows]
    finally:
        conn.close()


def state_view() -> dict:
    conn = connect()
    try:
        state = _state(conn)
        clock = int(state["clock_ms"])
        masked = bool(state["masked"])
        open_mask = conn.execute(
            "SELECT start_ms FROM mask_interval WHERE end_ms IS NULL "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
        screen_cue = timeline.current_screen(conn, clock, masked)
        return {
            "clock_ms": clock,
            "masked": masked,
            "current_seq": int(state["updated_seq"]),
            "open_mask": (
                {"start_ms": int(open_mask["start_ms"]), "end_ms": clock}
                if open_mask is not None
                else None
            ),
            "screen": {"clock_ms": clock, "masked": masked, "cue": screen_cue},
        }
    finally:
        conn.close()


def timeline_view() -> dict:
    conn = connect()
    try:
        state = _state(conn)
        return {
            "clock_ms": int(state["clock_ms"]),
            "masked": bool(state["masked"]),
            "pieces": timeline.build_timeline_pieces(conn),
        }
    finally:
        conn.close()


def reset_all() -> dict:
    from .db import reset_database

    reset_database()
    init_schema()
    return {"reset": True}


def seed_demo() -> dict:
    """重置并载入 /docs 演示剧本：遮屏跨句 + 恢复后改词所需的 5 条字幕。"""
    from .seed import DEMO_CUES, DEMO_CORRECTION_NO, DEMO_CUE_NO

    reset_all()
    seeded = [create_cue(CueCreate(**cue)) for cue in DEMO_CUES]
    return {
        "reset": True,
        "seeded": seeded,
        "demo_correction_no": DEMO_CORRECTION_NO,
        "demo_cue_no": DEMO_CUE_NO,
    }
