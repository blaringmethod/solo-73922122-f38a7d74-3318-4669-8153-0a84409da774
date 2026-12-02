"""播出时间线重建与回单区间计算。

语义模型（与 README / /docs 说明一致）：

* 播出时钟是毫秒轴，从 0 单调前进；一次 ``advance(to_ms)`` 把整段
  ``[旧时刻, 新时刻)`` 作为一段播出时间 traversed，一次可以跨过多条字幕。
* 推进 / 遮屏 / 恢复 / 更正都是 ``op_event`` 里按 ``seq`` 落库的事件，
  重建时严格按 ``seq`` 顺序应用，因此“落库顺序即生效顺序”。
* 遍历事件时，在“应用当前事件的变更之前”，先把 ``[游标, 本事件时钟戳)``
  记为一段原始显示段，配置（是否遮屏、各句当前版本）取自此前已落库的事件。
  更正事件自身所在的边界段使用的仍是**被替换的旧版本**——改词只影响往后。
* 回单区间 = 被替换版本所处的原始显示段，与该字幕 ``[start_ms, end_ms)``
  求交、剔除遮屏段、合并相邻区间。没求到交集就是空表。

长遮屏只体现为遮屏段的起止范围，不需要逐毫秒记录。

两种入口：

* :func:`walk_segments` / :func:`build_timeline_pieces`：完整事件序重放，
  供 ``GET /api/timeline`` 重建整条上屏时间轴使用。
* :func:`displayed_intervals_for_version`：**范围引擎**，勘误开单/签发专用。
  直播越久、逐次推进事件和其他字幕历史越多，全量重放越贵；范围引擎把
  “某版本实际显示过的时段”还原为四个范围输入，复杂度只与该句版本数和
  遮屏行数有关，与推进次数、其他字幕数量无关：

  1. 该句相邻版本行给出的版本生效窗口（版本起点/终点即更正事件时钟戳）；
  2. 该句固定区间 ``[start_ms, end_ms)`` 与当前播出时钟；
  3. 与窗口相交的遮屏范围行（开放遮屏按当前窗口上界截断）；
  4. 可选增量下界 ``since_clock``（签发时只补开单之后的新增实显）。

  它与事件重放在语义上等价：版本窗口边界即更正事件（改词只影响往后），
  遮屏范围按左闭右开整段扣除，但跳过了逐次推进记录和其他字幕的历史。
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from typing import Any


@dataclass
class RawSegment:
    """两个相邻事件时钟戳之间的一段，配置在该段内恒定。"""

    start_ms: int
    end_ms: int
    masked: bool
    #: cue_no -> (version_no, text)，该段生效的各句当前版本
    versions: dict[str, tuple[int, str]] = field(default_factory=dict)


def _load_events(conn: sqlite3.Connection, upto_seq: int | None) -> list[sqlite3.Row]:
    if upto_seq is None:
        sql = "SELECT seq, kind, clock_ms, detail FROM op_event ORDER BY seq"
        args: tuple[Any, ...] = ()
    else:
        sql = (
            "SELECT seq, kind, clock_ms, detail FROM op_event "
            "WHERE seq <= ? ORDER BY seq"
        )
        args = (upto_seq,)
    return list(conn.execute(sql, args).fetchall())


def walk_segments(
    conn: sqlite3.Connection, upto_seq: int | None = None
) -> list[RawSegment]:
    """按落库顺序重放事件，产出原始显示段（已丢弃零长度段）。"""
    cursor = 0
    masked = False
    versions: dict[str, tuple[int, str]] = {}
    segments: list[RawSegment] = []

    for ev in _load_events(conn, upto_seq):
        t = int(ev["clock_ms"])
        # 事件时钟戳单调不减（推进接口强制）；此处稳健处理相等/异常回退。
        seg_end = max(t, cursor)
        if seg_end > cursor:
            segments.append(
                RawSegment(cursor, seg_end, masked, dict(versions))
            )

        detail = json.loads(ev["detail"] or "{}")
        kind = ev["kind"]
        if kind == "cue_create":
            versions[str(detail["cue_no"])] = (0, str(detail["text"]))
        elif kind == "mask":
            masked = True
        elif kind == "recover":
            masked = False
        elif kind == "correct":
            versions[str(detail["cue_no"])] = (
                int(detail["new_version_no"]),
                str(detail["new_text"]),
            )
        # advance 不改变遮屏/版本；时钟推进已由本事件戳体现在分段边界上。
        cursor = seg_end

    return segments


def merge_intervals(intervals: list[tuple[int, int]]) -> list[dict[str, int]]:
    """合并相交/相邻的左闭右开区间，返回 ``[{"start_ms", "end_ms"}]``（升序）。"""
    cleaned = sorted(
        (int(a), int(b)) for a, b in intervals if b is not None and a is not None and b > a
    )
    merged: list[list[int]] = []
    for start, end in cleaned:
        if not merged or start > merged[-1][1]:
            merged.append([start, end])
        elif end > merged[-1][1]:
            merged[-1][1] = end
    return [{"start_ms": s, "end_ms": e} for s, e in merged]


def _event_clock_ms(conn: sqlite3.Connection, seq: int) -> int:
    row = conn.execute(
        "SELECT clock_ms FROM op_event WHERE seq = ?", (seq,)
    ).fetchone()
    if row is None:  # 健壮兜底：正常流程下版本 seq 必在 op_event 中
        return 0
    return int(row["clock_ms"])


def _version_window(
    conn: sqlite3.Connection, cue: sqlite3.Row, version_no: int
) -> tuple[int, int | None] | None:
    """某版本在时钟轴上的生效窗口 ``[lo, hi)``；``hi=None`` 表示至今仍生效。

    只查该句自己的相邻版本行：版本起点是其落库事件的时钟戳，终点是下一版本
    （即下一次对**同一句**更正）的事件时钟戳。其他字幕的历史与逐次推进事件
    都不参与——开单核对的只是“这句被替换版本可能上屏的时段”。
    """
    ver = conn.execute(
        "SELECT seq FROM cue_version WHERE cue_id = ? AND version_no = ?",
        (cue["id"], version_no),
    ).fetchone()
    if ver is None:
        return None
    lo = _event_clock_ms(conn, int(ver["seq"]))
    nxt = conn.execute(
        "SELECT seq FROM cue_version WHERE cue_id = ? AND version_no = ?",
        (cue["id"], version_no + 1),
    ).fetchone()
    hi = _event_clock_ms(conn, int(nxt["seq"])) if nxt is not None else None
    return lo, hi


def displayed_intervals_for_version(
    conn: sqlite3.Connection,
    cue_no: str,
    version_no: int,
    *,
    since_clock: int = 0,
    until_clock: int | None = None,
) -> list[dict[str, int]]:
    """计算某版本“实际显示过”的左闭右开区间（区间引擎，不重放推进事件）。

    所需输入只有四类，全部按主键/范围索引命中，与直播时长、推进次数、
    其他字幕的历史无关：

    1. 该句的固定区间 ``[start_ms, end_ms)`` 与当前播出时钟；
    2. 该句相邻两个版本行给出的版本生效窗口（见 :func:`_version_window`）；
    3. 与窗口相交的遮屏范围行（长遮屏也只是一行 ``[start,end)``）；
    4. 可选增量下界 ``since_clock``（签发时只核开单之后的新增实显）。

    与 :func:`walk_segments` 的事件重放在语义上等价：版本窗口边界即更正
    事件时钟戳（改词只影响往后），遮屏范围按左闭右开整段扣除。
    """
    cue = conn.execute(
        "SELECT id, cue_no, start_ms, end_ms, created_seq FROM cue "
        "WHERE cue_no = ?",
        (cue_no,),
    ).fetchone()
    if cue is None:
        return []

    window = _version_window(conn, cue, version_no)
    if window is None:
        return []
    ver_lo, ver_hi = window

    state = conn.execute("SELECT clock_ms FROM runtime_state WHERE id = 1").fetchone()
    clock_now = int(state["clock_ms"]) if state is not None else 0

    # 窗口上界：版本终点 / 字幕固定终点 / 当前时钟 / 调用方给定上界，取最小。
    hi = int(cue["end_ms"])
    if ver_hi is not None:
        hi = min(hi, ver_hi)
    if until_clock is not None:
        hi = min(hi, int(until_clock))
    hi = min(hi, clock_now)
    # 窗口下界：版本起点 / 字幕固定起点 / 增量起点，取最大。
    lo = max(int(cue["start_ms"]), ver_lo, int(since_clock))
    if hi <= lo:
        return []

    # 只取与本窗口相交的遮屏行（idx_mask_open 辅助；开放遮屏 end_ms IS NULL）。
    mask_rows = conn.execute(
        "SELECT start_ms, end_ms FROM mask_interval "
        "WHERE start_ms < ? AND (end_ms IS NULL OR end_ms > ?) "
        "ORDER BY start_ms",
        (hi, lo),
    ).fetchall()

    visible: list[list[int]] = [[lo, hi]]
    for row in mask_rows:
        m_lo = int(row["start_ms"])
        # 开放遮屏只可能延续到当前窗口上界，超出部分与本窗口无关。
        m_hi = hi if row["end_ms"] is None else int(row["end_ms"])
        remaining: list[list[int]] = []
        for seg_lo, seg_hi in visible:
            if m_hi <= seg_lo or m_lo >= seg_hi:
                remaining.append([seg_lo, seg_hi])  # 遮屏段与本可见段不相交
                continue
            if m_lo > seg_lo:
                remaining.append([seg_lo, m_lo])
            if m_hi < seg_hi:
                remaining.append([m_hi, seg_hi])
        visible = remaining

    return merge_intervals([(a, b) for a, b in visible])


def current_screen(
    conn: sqlite3.Connection, clock_ms: int, masked: bool
) -> dict[str, Any] | None:
    """当前时钟时刻 ``t`` 屏幕上应显示的内容（左闭右开命中唯一字幕 + 最新版本）。"""
    if masked:
        return None
    row = conn.execute(
        """
        SELECT c.cue_no AS cue_no,
               c.start_ms AS start_ms,
               c.end_ms   AS end_ms,
               cv.version_no AS version_no,
               cv.text     AS text
          FROM cue c
          JOIN cue_version cv ON cv.cue_id = c.id
         WHERE c.start_ms <= ? AND c.end_ms > ?
           AND cv.version_no = (
               SELECT MAX(version_no) FROM cue_version WHERE cue_id = c.id
           )
         ORDER BY c.start_ms
         LIMIT 1
        """,
        (clock_ms, clock_ms),
    ).fetchone()
    return dict(row) if row is not None else None


def build_timeline_pieces(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """重建到当前时钟为止的完整实际上屏时间轴（裁剪到每条字幕区间并合并相邻同态段）。

    产出的每一段形如：

    * ``{"kind": "cue", "start_ms", "end_ms", "cue_no", "version_no", "text"}``
    * ``{"kind": "masked", "start_ms", "end_ms"}``
    * ``{"kind": "gap", "start_ms", "end_ms"}``（无字幕命中或字幕尚未入库）
    """
    raw_pieces: list[dict[str, Any]] = []

    for seg in walk_segments(conn):
        if seg.masked:
            raw_pieces.append(
                {"kind": "masked", "start_ms": seg.start_ms, "end_ms": seg.end_ms}
            )
            continue

        cues = conn.execute(
            """
            SELECT id, cue_no, start_ms, end_ms FROM cue
             WHERE start_ms < ? AND end_ms > ?
             ORDER BY start_ms
            """,
            (seg.end_ms, seg.start_ms),
        ).fetchall()

        cursor = seg.start_ms
        for cue in cues:
            lo = max(seg.start_ms, int(cue["start_ms"]))
            hi = min(seg.end_ms, int(cue["end_ms"]))
            if lo > cursor:
                raw_pieces.append(
                    {"kind": "gap", "start_ms": cursor, "end_ms": lo}
                )
            version = seg.versions.get(str(cue["cue_no"]))
            if version is None:
                raw_pieces.append({"kind": "gap", "start_ms": lo, "end_ms": hi})
            else:
                raw_pieces.append(
                    {
                        "kind": "cue",
                        "start_ms": lo,
                        "end_ms": hi,
                        "cue_no": str(cue["cue_no"]),
                        "version_no": int(version[0]),
                        "text": version[1],
                    }
                )
            cursor = hi

        if cursor < seg.end_ms:
            raw_pieces.append(
                {"kind": "gap", "start_ms": cursor, "end_ms": seg.end_ms}
            )

    # 合并相邻且屏幕状态完全相同的片段（跨事件边界的同版本连续显示）。
    merged: list[dict[str, Any]] = []
    for piece in raw_pieces:
        if not merged or piece["start_ms"] != merged[-1]["end_ms"]:
            merged.append(dict(piece))
            continue
        last = merged[-1]
        same = last["kind"] == piece["kind"]
        if same and last["kind"] == "cue":
            same = (
                last["cue_no"] == piece["cue_no"]
                and last["version_no"] == piece["version_no"]
            )
        if same:
            last["end_ms"] = piece["end_ms"]
        else:
            merged.append(dict(piece))
    return merged
