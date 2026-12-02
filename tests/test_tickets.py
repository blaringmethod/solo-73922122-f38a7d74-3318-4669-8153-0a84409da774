"""开单 / 签发两阶段勘误单的语义自测（对应本次 /api/corrections 优化）。

覆盖：
* 开单只核本句被替换版本可能上屏的时段，区间与一次性勘误/时间轴重放一致；
* 核对期间推进 / 遮屏 / 恢复照常，签发时新增实显被纳入，已核区间直接沿用；
* 期间只有推进/遮屏/恢复时已核区间冻结不变；
* 同句另一张单先落库 → 按签发时实际被替换的版本开单（改锚）；
* 同号重开/重发幂等、跨通道同号 409、未开单签发 404；
* 改词与回单同事务（写入失败整体不落库）；
* 旧 SQLite 库（无 correction_ticket 表）启动后自动补齐且旧回单可读；
* 范围引擎不随推进次数/其他字幕历史增长而多扫数据。
"""
from __future__ import annotations

import sqlite3

from app import db as db_module
from app import timeline


class _InstrumentedConnection(sqlite3.Connection):
    """带 execute 钩子的连接：sqlite3.Connection 为 C 级不可变类型，无法直接 monkeypatch。"""

    execute_hook = None  # 类级钩子：(sql) -> 可抛异常

    def execute(self, sql, params=()):
        if self.execute_hook is not None:
            self.execute_hook(sql)
        return super().execute(sql, params)


def _patch_connect(monkeypatch, hook=None):
    def factory():
        conn = _InstrumentedConnection(db_module.DB_PATH, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute_hook = hook
        return conn

    monkeypatch.setattr(db_module, "connect", factory)
    return factory


def _spy_connection(log: list[str]) -> _InstrumentedConnection:
    """直连当前测试库并装上 SQL 记录钩子（绕过可能已被打补丁的 connect 工厂）。"""
    conn = _InstrumentedConnection(db_module.DB_PATH, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # WAL 下新连接首次读会固定快照；先把已提交帧并入主库，确保看到最新数据
    conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
    conn.execute_hook = lambda sql: log.append(sql)
    return conn


def _open(client, no, cue, text="改后文本"):
    return client.post(
        "/api/corrections/tickets",
        json={"correction_no": no, "cue_no": cue, "new_text": text},
    )


# ---------------------------------------------------------- 开单核对与时间轴等价

def test_ticket_open_checks_only_target_cue_window(client):
    client.post(
        "/api/cues",
        json={"cue_no": "A", "text": "错词句子", "start_ms": 0, "end_ms": 20000},
    )
    # 另一字幕的大量推进历史不应影响 A 的核对结果
    client.post(
        "/api/cues",
        json={"cue_no": "B", "text": "别的句子", "start_ms": 20000, "end_ms": 40000},
    )
    client.post("/api/clock/advance", json={"to_ms": 2000})
    client.post("/api/mask")
    client.post("/api/clock/advance", json={"to_ms": 4000})
    client.post("/api/recover")
    client.post("/api/clock/advance", json={"to_ms": 6000})

    r = _open(client, "T-1", "A")
    assert r.status_code == 201, r.text
    ticket = r.json()
    assert ticket["status"] == "open"
    assert ticket["anchored_version_no"] == 0
    assert ticket["check_clock_ms"] == 6000
    assert ticket["checked_intervals"] == [
        {"start_ms": 0, "end_ms": 2000},
        {"start_ms": 4000, "end_ms": 6000},
    ]
    assert ticket["checked_total_ms"] == 4000
    assert ticket["issued_correction_no"] is None

    # 开单不产生版本、不写更正、不产生 op_event
    cue = client.get("/api/cues/A").json()
    assert len(cue["versions"]) == 1
    assert client.get("/api/corrections").json() == []


def test_open_then_issue_includes_new_display_and_reuses_checked(client):
    client.post(
        "/api/cues",
        json={"cue_no": "A", "text": "错词句子", "start_ms": 0, "end_ms": 30000},
    )
    client.post("/api/clock/advance", json={"to_ms": 2000})
    client.post("/api/mask")
    client.post("/api/clock/advance", json={"to_ms": 4000})
    client.post("/api/recover")
    client.post("/api/clock/advance", json={"to_ms": 6000})

    opened = _open(client, "T-1", "A").json()
    assert opened["checked_intervals"] == [
        {"start_ms": 0, "end_ms": 2000},
        {"start_ms": 4000, "end_ms": 6000},
    ]

    # 核对期间：控场照常推进、遮屏、恢复
    client.post("/api/clock/advance", json={"to_ms": 8000})  # 实显 [6000,8000)
    client.post("/api/mask")
    client.post("/api/clock/advance", json={"to_ms": 10000})  # 遮屏，不计
    client.post("/api/recover")
    client.post("/api/clock/advance", json={"to_ms": 12000})  # 实显 [10000,12000)

    r = client.post("/api/corrections/tickets/T-1/issue")
    assert r.status_code == 201, r.text
    receipt = r.json()
    assert receipt["replayed"] is False
    assert receipt["replaced_version_no"] == 0
    assert receipt["new_version_no"] == 1
    # 已核两段沿用 + 核对期间新增两段（遮屏 [8000,10000) 不计）
    assert receipt["displayed_intervals"] == [
        {"start_ms": 0, "end_ms": 2000},
        {"start_ms": 4000, "end_ms": 8000},
        {"start_ms": 10000, "end_ms": 12000},
    ]
    assert receipt["displayed_total_ms"] == 8000

    ticket = client.get("/api/corrections/tickets/T-1").json()
    assert ticket["status"] == "issued"
    assert ticket["issued_correction_no"] == "T-1"
    assert ticket["displayed_intervals"] == receipt["displayed_intervals"]
    # 回单已按原格式落库，GET 可取回
    saved = client.get("/api/corrections/T-1").json()
    assert saved["displayed_intervals"] == receipt["displayed_intervals"]
    assert saved["replayed"] is False


def test_checked_intervals_frozen_when_only_advance_mask_recover(client):
    """期间只有推进/遮屏/恢复、且没有该句新增实显时，已核区间原样沿用。"""
    client.post(
        "/api/cues",
        json={"cue_no": "A", "text": "错词", "start_ms": 0, "end_ms": 50000},
    )
    client.post("/api/clock/advance", json={"to_ms": 3000})
    opened = _open(client, "T-1", "A").json()
    assert opened["checked_intervals"] == [{"start_ms": 0, "end_ms": 3000}]

    # 核对期间全程遮屏：推进 / 恢复都不产生该句的新实显
    client.post("/api/mask")
    client.post("/api/clock/advance", json={"to_ms": 9000})
    client.post("/api/recover")  # @9000 恢复，恢复点之后时钟不再前进
    state = client.get("/api/state").json()
    assert state["clock_ms"] == 9000 and state["masked"] is False

    receipt = client.post("/api/corrections/tickets/T-1/issue").json()
    # 已核区间直接沿用，无新增
    assert receipt["displayed_intervals"] == [{"start_ms": 0, "end_ms": 3000}]
    assert receipt["displayed_total_ms"] == 3000


def test_reanchor_when_another_correction_lands_during_check(client):
    client.post(
        "/api/cues",
        json={"cue_no": "A", "text": "错词v0", "start_ms": 0, "end_ms": 50000},
    )
    client.post("/api/clock/advance", json={"to_ms": 2000})
    # 第一张单开单：锚定 v0，已核 [0,2000)
    opened = _open(client, "T-1", "A", text="第一次改").json()
    assert opened["anchored_version_no"] == 0

    # 同句另一张单先落库（一次性通道），v0 -> v1
    client.post("/api/clock/advance", json={"to_ms": 4000})
    other = client.post(
        "/api/corrections",
        json={"correction_no": "OTHER-1", "cue_no": "A", "new_text": "抢先版本v1"},
    )
    assert other.status_code == 201
    assert other.json()["replaced_version_no"] == 0

    # v1 又实显了一段
    client.post("/api/clock/advance", json={"to_ms": 6000})

    # 签发 T-1：按签发时实际被替换的版本 v1 开单
    r = client.post("/api/corrections/tickets/T-1/issue")
    assert r.status_code == 201, r.text
    receipt = r.json()
    assert receipt["replaced_version_no"] == 1
    assert receipt["replaced_text"] == "抢先版本v1"
    assert receipt["new_version_no"] == 2
    # v1 生效于 4000，实显窗口 [4000,6000)；开单时的 v0 已核区间不沿用
    assert receipt["displayed_intervals"] == [
        {"start_ms": 4000, "end_ms": 6000}
    ]

    ticket = client.get("/api/corrections/tickets/T-1").json()
    assert ticket["anchored_version_no"] == 0  # 开单锚点保留
    assert ticket["replaced_version_no"] == 1  # 实际替换版本改锚


def test_ticket_idempotent_reopen_and_reissue(client):
    client.post(
        "/api/cues",
        json={"cue_no": "A", "text": "错词", "start_ms": 0, "end_ms": 10000},
    )
    client.post("/api/clock/advance", json={"to_ms": 1000})
    payload = {"correction_no": "T-1", "cue_no": "A", "new_text": "新词"}

    first = client.post("/api/corrections/tickets", json=payload)
    assert first.status_code == 201
    again = client.post("/api/corrections/tickets", json=payload)
    assert again.status_code == 201  # 同号同内容重开：返回原单快照，不新建
    assert again.json()["checked_intervals"] == first.json()["checked_intervals"]
    tickets = client.get("/api/corrections/tickets").json()
    assert [t["correction_no"] for t in tickets] == ["T-1"]

    # 同号不同内容 -> 409
    conflict = client.post(
        "/api/corrections/tickets",
        json={"correction_no": "T-1", "cue_no": "A", "new_text": "别的内容"},
    )
    assert conflict.status_code == 409

    issue = client.post("/api/corrections/tickets/T-1/issue")
    assert issue.status_code == 201
    replay = client.post("/api/corrections/tickets/T-1/issue")
    assert replay.status_code == 200
    assert replay.headers.get("x-idempotent-replay") == "1"
    assert replay.json()["replayed"] is True
    assert (
        replay.json()["displayed_intervals"]
        == issue.json()["displayed_intervals"]
    )
    # 重复签发只产生一个新版本
    cue = client.get("/api/cues/A").json()
    assert [v["version_no"] for v in cue["versions"]] == [0, 1]


def test_ticket_404_and_cross_channel_number_conflict(client):
    client.post(
        "/api/cues",
        json={"cue_no": "A", "text": "错词", "start_ms": 0, "end_ms": 10000},
    )
    # 未开单直接签发 -> 404
    r = client.post("/api/corrections/tickets/NOPE/issue")
    assert r.status_code == 404
    assert client.get("/api/corrections/tickets/NOPE").status_code == 404

    # 开单后同号走一次性通道 -> 409（号段共用，必须走签发）
    _open(client, "T-9", "A")
    r = client.post(
        "/api/corrections",
        json={"correction_no": "T-9", "cue_no": "A", "new_text": "改后文本"},
    )
    assert r.status_code == 409

    # 已签发的号再开单 -> 409
    client.post("/api/corrections/tickets/T-9/issue")
    assert _open(client, "T-9", "A").status_code == 409


def test_ticket_issue_is_atomic(client, monkeypatch):
    from app import service as service_module
    from app.db import DB_PATH

    client.post(
        "/api/cues",
        json={"cue_no": "A", "text": "错词", "start_ms": 0, "end_ms": 10000},
    )
    client.post("/api/clock/advance", json={"to_ms": 1500})
    _open(client, "T-1", "A")

    calls = {"n": 0}

    def hook(sql: str) -> None:
        # 写回单区间表时注入失败：整个事务必须回滚
        if "INSERT INTO receipt_interval" in sql:
            calls["n"] += 1
            raise sqlite3.OperationalError("injected write failure")

    # service 在导入时已绑定 connect，需同时替换两个模块的引用
    _patch_connect(monkeypatch, hook)
    monkeypatch.setattr(service_module, "connect", db_module.connect)

    import pytest as _pytest

    with _pytest.raises(sqlite3.OperationalError, match="injected write failure"):
        client.post("/api/corrections/tickets/T-1/issue")
    monkeypatch.undo()
    assert calls["n"] == 1

    # 改词与回单都没落库：无新版本、无回单、勘误单仍为 open 可重试
    conn = sqlite3.connect(DB_PATH)
    try:
        assert conn.execute("SELECT COUNT(*) FROM correction").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM receipt_interval").fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM cue_version WHERE correction_no IS NOT NULL"
        ).fetchone()[0] == 0
        status = conn.execute(
            "SELECT status FROM correction_ticket WHERE correction_no='T-1'"
        ).fetchone()[0]
        assert status == "open"
    finally:
        conn.close()

    # 重试可成功
    ok = client.post("/api/corrections/tickets/T-1/issue")
    assert ok.status_code == 201
    assert ok.json()["displayed_intervals"] == [{"start_ms": 0, "end_ms": 1500}]


def test_legacy_sqlite_db_auto_upgrades_and_stays_readable(tmp_path, monkeypatch):
    """旧库（只有原 6 张表、无 correction_ticket）启动后自动补表且旧回单可读。"""
    legacy = tmp_path / "legacy.db"
    monkeypatch.setattr(db_module, "DB_PATH", str(legacy))

    # 用当前 schema 建库并产生一张旧回单，再模拟旧版本删掉新表
    db_module.init_db()
    conn = sqlite3.connect(legacy)
    try:
        conn.execute("DROP TABLE IF EXISTS correction_ticket")
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert "correction_ticket" not in tables
    finally:
        conn.close()

    # 重新初始化（模拟服务重启）：IF NOT EXISTS 增量补表
    db_module.init_db()
    conn = sqlite3.connect(legacy)
    try:
        cols = {
            r[1]
            for r in conn.execute("PRAGMA table_info(correction_ticket)").fetchall()
        }
        assert {"correction_no", "status", "checked_intervals", "check_clock_ms"} <= cols
    finally:
        conn.close()

    # 同一文件上跑完整两阶段流程，验证升级后的库功能正常
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as c:
        c.post(
            "/api/cues",
            json={"cue_no": "L", "text": "旧库句子", "start_ms": 0, "end_ms": 9000},
        )
        c.post("/api/clock/advance", json={"to_ms": 1200})
        r = _open(c, "LEGACY-T", "L")
        assert r.status_code == 201
        r = c.post("/api/corrections/tickets/LEGACY-T/issue")
        assert r.status_code == 201
        assert r.json()["displayed_intervals"] == [{"start_ms": 0, "end_ms": 1200}]


def test_range_engine_avoids_replay_and_other_cue_history(client, monkeypatch):
    """引擎输入只与本句版本窗口/遮屏行有关：推进 1 次和 500 次结果一致、开销不随其增长。"""
    client.post(
        "/api/cues",
        json={"cue_no": "A", "text": "错词", "start_ms": 0, "end_ms": 1_000_000},
    )
    # 先制造遮屏 [200,300)
    client.post("/api/clock/advance", json={"to_ms": 200})
    client.post("/api/mask")
    client.post("/api/clock/advance", json={"to_ms": 300})
    client.post("/api/recover")
    # 再用 200 次小步推进 + 200 条其他字幕，把 op_event 历史和无关字幕堆起来
    for k in range(301, 501):
        client.post(
            "/api/cues",
            json={
                "cue_no": f"B{k}",
                "text": "噪声字幕",
                "start_ms": 1_000_000 + k * 10,
                "end_ms": 1_000_000 + k * 10 + 5,
            },
        )
        client.post("/api/clock/advance", json={"to_ms": k})

    queried: list[str] = []
    # 写入全部完成后再开只读连接（WAL 下长连接会持有旧快照，看不到新遮屏行）
    conn = _spy_connection(queried)
    try:
        intervals = timeline.displayed_intervals_for_version(conn, "A", 0)
    finally:
        conn.close()

    assert intervals == [
        {"start_ms": 0, "end_ms": 200},
        {"start_ms": 300, "end_ms": 500},
    ]
    # 引擎不应扫描 op_event 全量推进记录（500 次推进只对应 1 次按 seq 主键取时钟），
    # 也不应扫描任何其他字幕（B301..B500 的历史完全不参与）。
    joined = "\n".join(queried)
    assert joined.count("FROM op_event") == 1
    assert "FROM cue WHERE cue_no = ?" in joined
    assert "FROM cue_version WHERE cue_id = ?" in joined
    # 唯一的 cue 行查询带编号参数，不存在全表扫字幕
    cue_queries = [q for q in queried if "FROM cue " in q]
    assert all("WHERE cue_no = ?" in q for q in cue_queries)
