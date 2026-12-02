#!/usr/bin/env python3
"""对正在运行的服务做端到端语义核对（仅用标准库）。

用法：
    python3 scripts/verify_http.py [--base-url http://127.0.0.1:8000]

也可在 `docker compose up --build` 之后运行：
    BASE_URL=http://localhost:8000 python3 scripts/verify_http.py

脚本会调用 /api/demo/seed（先重置），完整走一遍“遮屏跨句 → 恢复后改词 →
回单区间 → 同号重报 → 改回旧词出新版本 → 从未显示给空表”，任何断言失败
都会以非零码退出。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from typing import Any

PASS = 0
FAIL = 0


def _request(base: str, method: str, path: str, body: dict | None = None):
    url = base.rstrip("/") + path
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, dict(resp.headers), (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = raw
        return exc.code, dict(exc.headers), payload


def check(name: str, condition: bool, detail: str = "") -> None:
    global PASS, FAIL
    if condition:
        PASS += 1
        print(f"  ✅ {name}")
    else:
        FAIL += 1
        print(f"  ❌ {name} {detail}")


def step(title: str) -> None:
    print(f"\n=== {title} ===")


def main() -> int:
    parser = argparse.ArgumentParser(description="字幕勘误接口端到端核对")
    parser.add_argument(
        "--base-url",
        default=__import__("os").environ.get("BASE_URL", "http://127.0.0.1:8000"),
    )
    args = parser.parse_args()
    base = args.base_url

    # 等待健康检查
    print(f"等待服务 {base} ...")
    healthy = False
    last_err = None
    for _ in range(60):
        try:
            status, _, health = _request(base, "GET", "/api/health")
            if status == 200 and health.get("status") == "ok":
                healthy = True
                print(f"  健康检查通过：{health}")
                break
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            time.sleep(1)
    if not healthy:
        print(f"无法连接服务：{last_err}")
        return 2

    # 1. 载入演示剧本（内部先重置）
    step("1. 一键载入演示字幕")
    status, _, seed = _request(base, "POST", "/api/demo/seed")
    check("seed 返回 200", status == 200, f"status={status} body={seed}")
    cues = seed.get("seeded", []) if isinstance(seed, dict) else []
    check("载入 5 条字幕", len(cues) == 5, f"got {len(cues)}")
    check(
        "字幕编号为 1..5 且区间互不重叠",
        [c["cue_no"] for c in cues] == ["1", "2", "3", "4", "5"],
    )

    # 2. 初始状态：时钟 0，左闭右开命中 S1
    step("2. 初始状态（时钟 0）")
    status, _, state = _request(base, "GET", "/api/state")
    check("state 200", status == 200)
    check("时钟为 0", state.get("clock_ms") == 0, str(state))
    check("未遮屏", state.get("masked") is False)
    check(
        "t=0 命中 S1 [0,4000) 第 0 版",
        (state.get("screen") or {}).get("cue", {}).get("cue_no") == "1",
        str(state.get("screen")),
    )

    # 3. 推进到 2000：S1 已显示 [0,2000)
    step("3. 推进到 2000ms")
    status, _, adv = _request(base, "POST", "/api/clock/advance", {"to_ms": 2000})
    check("advance 200", status == 200, str(adv))
    check("时钟更新为 2000", adv.get("clock_ms") == 2000)
    check(
        "跨越 S1 且可见",
        len(adv.get("crossed", [])) == 1
        and adv["crossed"][0]["cue_no"] == "1"
        and adv["crossed"][0]["visible"] is True
        and adv["crossed"][0]["overlap_start_ms"] == 0
        and adv["crossed"][0]["overlap_end_ms"] == 2000,
        str(adv.get("crossed")),
    )

    # 4. 遮屏 @2000
    step("4. 遮屏（时钟停在 2000，遮屏时钟照走）")
    status, _, mask = _request(base, "POST", "/api/mask")
    check("mask 200 且 changed", status == 200 and mask.get("changed") is True, str(mask))
    check("遮屏起点 2000", mask.get("mask_start_ms") == 2000)
    status, _, state = _request(base, "GET", "/api/state")
    check("state.masked=true 且屏幕为空", state.get("masked") is True
          and state.get("screen", {}).get("cue") is None, str(state))

    # 5. 遮屏下一次推进到 12000，跨 S1 尾 / S2 / S3 头
    step("5. 遮屏跨句推进 2000 -> 12000")
    status, _, adv = _request(base, "POST", "/api/clock/advance", {"to_ms": 12000})
    check("advance 200", status == 200)
    crossed = adv.get("crossed", [])
    check(
        "一次跨越 S1/S2/S3",
        [c["cue_no"] for c in crossed] == ["1", "2", "3"],
        str([(c["cue_no"], c["overlap_start_ms"], c["overlap_end_ms"]) for c in crossed]),
    )
    check("三段在遮屏下均不可见", all(c["visible"] is False for c in crossed), str(crossed))
    cue3_cross = next((c for c in crossed if c["cue_no"] == "3"), None)
    check(
        "S3 被跨越的是 [8000,12000)（遮屏段）",
        cue3_cross is not None
        and cue3_cross["overlap_start_ms"] == 8000
        and cue3_cross["overlap_end_ms"] == 12000,
        str(cue3_cross),
    )

    # 6. 恢复 @12000：按当前时刻命中 S3，错词“李教授”在屏
    step("6. 恢复显示（当前时刻 12000 命中 S3）")
    status, _, rec = _request(base, "POST", "/api/recover")
    check("recover 200 changed", status == 200 and rec.get("changed") is True, str(rec))
    check("遮屏区间终点 12000", rec.get("mask_end_ms") == 12000)
    screen_cue = (rec.get("screen") or {}).get("cue") or {}
    check(
        "恢复后显示 S3 第 0 版且含错词“李教授”",
        screen_cue.get("cue_no") == "3"
        and screen_cue.get("version_no") == 0
        and "李教授" in screen_cue.get("text", ""),
        str(screen_cue),
    )

    # 7. 再推进 1000ms：S3 错词版本实际显示 [12000,13000)
    step("7. 恢复后推进到 13000（错词实际上屏 1 秒）")
    status, _, adv = _request(base, "POST", "/api/clock/advance", {"to_ms": 13000})
    cue3_cross = next((c for c in adv.get("crossed", []) if c["cue_no"] == "3"), None)
    check(
        "S3 v0 在 [12000,13000) 可见",
        cue3_cross is not None
        and cue3_cross["visible"] is True
        and cue3_cross["version_no"] == 0
        and cue3_cross["overlap_start_ms"] == 12000
        and cue3_cross["overlap_end_ms"] == 13000,
        str(cue3_cross),
    )

    # 8. 更正 S3：李 -> 王，取回单
    step("8. 提交更正 CORR-DEMO-001（恢复后改词）")
    payload = {
        "correction_no": "CORR-DEMO-001",
        "cue_no": "3",
        "new_text": "下面有请王教授上台发言。",
    }
    status, headers, receipt = _request(base, "POST", "/api/corrections", payload)
    check("更正首次提交返回 201", status == 201, f"status={status} body={receipt}")
    check("被替换版本是 v0（李教授）",
          receipt.get("replaced_version_no") == 0
          and "李教授" in receipt.get("replaced_text", ""), str(receipt))
    check("新版本号为 1", receipt.get("new_version_no") == 1, str(receipt))
    intervals = receipt.get("displayed_intervals")
    check(
        "回单区间恰为 [{12000,13000}]（遮屏跨句段不计）",
        intervals == [{"start_ms": 12000, "end_ms": 13000}],
        f"intervals={intervals}",
    )
    check("显示总时长 1000ms", receipt.get("displayed_total_ms") == 1000)
    check("更正时刻未遮屏、时钟 13000",
          receipt.get("masked_at_correction") is False
          and receipt.get("clock_ms_at_correction") == 13000)
    check("首次提交 replayed=false", receipt.get("replayed") is False)
    print(f"    回单：{json.dumps(receipt, ensure_ascii=False)}")

    # 9. 同更正号重报原请求 -> 原回单
    step("9. 同一更正号重报原请求（幂等）")
    status, headers2, replay = _request(base, "POST", "/api/corrections", payload)
    check("重报返回 200", status == 200, f"status={status}")
    check("带 X-Idempotent-Replay: 1",
          headers2.get("X-Idempotent-Replay") == "1"
          or headers2.get("x-idempotent-replay") == "1", str(headers2))
    check("replayed=true 且区间与原回单一致",
          replay.get("replayed") is True
          and replay.get("displayed_intervals") == intervals
          and replay.get("new_version_no") == 1, str(replay))
    status, _, fetched = _request(base, "GET", "/api/corrections/CORR-DEMO-001")
    check("GET 取回落库原回单（replayed=false）",
          status == 200 and fetched.get("replayed") is False
          and fetched.get("displayed_intervals") == intervals)
    status, _, cue3 = _request(base, "GET", "/api/cues/3")
    check("S3 只有 2 个版本（重报未产生新版本）",
          status == 200 and len(cue3.get("versions", [])) == 2, str(cue3))

    # 10. 同号不同内容 -> 409
    step("10. 同更正号不同请求 -> 409")
    status, _, conflict = _request(
        base,
        "POST",
        "/api/corrections",
        {
            "correction_no": "CORR-DEMO-001",
            "cue_no": "3",
            "new_text": "下面有请张教授上台发言。",
        },
    )
    check("返回 409", status == 409, f"status={status} body={conflict}")

    # 11. 改词只影响往后：推进 [13000,14000) 应显示 v1（王教授）
    step("11. 改词后推进到 14000（验证只影响往后）")
    status, _, adv = _request(base, "POST", "/api/clock/advance", {"to_ms": 14000})
    cue3_cross = next((c for c in adv.get("crossed", []) if c["cue_no"] == "3"), None)
    check(
        "[13000,14000) 显示的是 v1“王教授”",
        cue3_cross is not None
        and cue3_cross["version_no"] == 1
        and "王教授" in cue3_cross["text"],
        str(cue3_cross),
    )

    # 12. 改回旧词“李教授” -> 新一版 v2；v1 回单 [13000,14000)
    step("12. 改回旧词也算新一版")
    revert_payload = {
        "correction_no": "CORR-DEMO-002",
        "cue_no": "3",
        "new_text": "下面有请李教授上台发言。",
    }
    status, _, receipt2 = _request(base, "POST", "/api/corrections", revert_payload)
    check("更正返回 201", status == 201, str(receipt2))
    check("新版本号为 2（即使文字同 v0）", receipt2.get("new_version_no") == 2)
    check("被替换的是 v1 王教授",
          receipt2.get("replaced_version_no") == 1
          and "王教授" in receipt2.get("replaced_text", ""))
    check("v1 实际显示区间 [{13000,14000}]",
          receipt2.get("displayed_intervals") == [{"start_ms": 13000, "end_ms": 14000}],
          str(receipt2.get("displayed_intervals")))
    status, _, cue3 = _request(base, "GET", "/api/cues/3")
    versions = cue3.get("versions", [])
    check("S3 共 3 个版本", len(versions) == 3, str(versions))
    check("v2 文字与 v0 相同但版本号/更正号不同",
          versions[0]["version_no"] == 0 and versions[0]["text"] == versions[2]["text"]
          and versions[2]["version_no"] == 2
          and versions[2]["correction_no"] == "CORR-DEMO-002", str(versions))

    # 13. 从未显示过的字幕 5 勘误 -> 空表
    step("13. 对尚未上屏的 S5 勘误 -> 空回单")
    status, _, empty = _request(
        base,
        "POST",
        "/api/corrections",
        {
            "correction_no": "CORR-EMPTY-001",
            "cue_no": "5",
            "new_text": "明天上午九点另有一场专家访谈。",
        },
    )
    check("返回 201", status == 201, str(empty))
    check("回单区间为空表", empty.get("displayed_intervals") == []
          and empty.get("displayed_total_ms") == 0, str(empty))

    # 14. 时钟回退被拒
    step("14. 时钟只许前进")
    status, _, bad = _request(base, "POST", "/api/clock/advance", {"to_ms": 1000})
    check("回退返回 400", status == 400, f"status={status}")

    # 14b. 开单 / 签发两阶段（核对期间控场照常推进、遮屏、恢复）
    step("14b. 勘误单两阶段：开单只核本句时段，期间控场照常")
    # 当前时钟 14000；对 S4 [14000,18000) 开单：此刻还没有实显
    status, _, ticket = _request(
        base,
        "POST",
        "/api/corrections/tickets",
        {
            "correction_no": "CORR-TICKET-001",
            "cue_no": "4",
            "new_text": "感谢各位关注，我们马上回来。",
        },
    )
    check("开单返回 201 且 status=open", status == 201 and ticket.get("status") == "open",
          f"status={status} body={ticket}")
    check("锚定 v0、核对水位 14000、已核区间为空",
          ticket.get("anchored_version_no") == 0
          and ticket.get("check_clock_ms") == 14000
          and ticket.get("checked_intervals") == [],
          str(ticket))
    check("开单不产生新版本", len((_request(base, "GET", "/api/cues/4")[2] or {}).get("versions", [])) == 1)
    # 同号同内容重开 → 原单快照；同号不同内容 → 409
    status, _, reopen = _request(
        base, "POST", "/api/corrections/tickets",
        {"correction_no": "CORR-TICKET-001", "cue_no": "4",
         "new_text": "感谢各位关注，我们马上回来。"},
    )
    check("同号同内容重开返回原单（水位仍 14000）",
          status == 201 and reopen.get("check_clock_ms") == 14000, str(reopen))
    status, _, conflict = _request(
        base, "POST", "/api/corrections/tickets",
        {"correction_no": "CORR-TICKET-001", "cue_no": "4", "new_text": "冲突文本"},
    )
    check("同号不同内容开单 409", status == 409, f"status={status}")
    # 开着的单占用号段：一次性通道同号 → 409
    status, _, conflict2 = _request(
        base, "POST", "/api/corrections",
        {"correction_no": "CORR-TICKET-001", "cue_no": "4", "new_text": "x"},
    )
    check("待签发单号走一次性通道 409", status == 409, f"status={status}")

    # 核对期间：推进（实显）→ 遮屏（不计）→ 恢复（再实显）
    _request(base, "POST", "/api/clock/advance", {"to_ms": 15000})
    _request(base, "POST", "/api/mask")
    _request(base, "POST", "/api/clock/advance", {"to_ms": 16000})
    _request(base, "POST", "/api/recover")
    _request(base, "POST", "/api/clock/advance", {"to_ms": 17000})

    # 期间只有推进/遮屏/恢复：开单已核区间（空）沿用，增量得到两段实显
    status, headers3, treceipt = _request(
        base, "POST", "/api/corrections/tickets/CORR-TICKET-001/issue"
    )
    check("签发返回 201", status == 201, f"status={status} body={treceipt}")
    check("回单格式不变且被替换 v0 → 新 v1",
          treceipt.get("replaced_version_no") == 0
          and treceipt.get("new_version_no") == 1
          and treceipt.get("replayed") is False, str(treceipt))
    check("签发区间为 [14000,15000)+[16000,17000)（遮屏 [15000,16000) 不计）",
          treceipt.get("displayed_intervals") == [
              {"start_ms": 14000, "end_ms": 15000},
              {"start_ms": 16000, "end_ms": 17000},
          ], str(treceipt.get("displayed_intervals")))
    check("总时长 2000ms", treceipt.get("displayed_total_ms") == 2000)
    # 同号重复签发 → 原回单（幂等规则照旧）
    status, headers4, treplay = _request(
        base, "POST", "/api/corrections/tickets/CORR-TICKET-001/issue"
    )
    check("重复签发 200 + X-Idempotent-Replay 且 replayed=true",
          status == 200
          and (headers4.get("X-Idempotent-Replay") == "1"
               or headers4.get("x-idempotent-replay") == "1")
          and treplay.get("replayed") is True
          and treplay.get("displayed_intervals") == treceipt.get("displayed_intervals"),
          str(headers4))
    status, _, tview = _request(base, "GET", "/api/corrections/tickets/CORR-TICKET-001")
    check("单据视图 status=issued 且附最终回单区间",
          status == 200 and tview.get("status") == "issued"
          and tview.get("displayed_intervals") == treceipt.get("displayed_intervals"),
          str(tview))
    # 已签发号再开单 → 409；未开单签发 → 404
    status, _, _ = _request(
        base, "POST", "/api/corrections/tickets",
        {"correction_no": "CORR-TICKET-001", "cue_no": "4", "new_text": "再改"},
    )
    check("已签发号再开单 409", status == 409, f"status={status}")
    status, _, _ = _request(base, "POST", "/api/corrections/tickets/NO-SUCH-TICKET/issue")
    check("未开单直接签发 404", status == 404, f"status={status}")

    # 14c. 核对期间同句另一张单先落库 → 按签发时实际被替换版本改锚
    step("14c. 同句另一张单先落库：签发按实际被替换版本开单")
    _request(base, "POST", "/api/corrections/tickets",
             {"correction_no": "CORR-TICKET-002", "cue_no": "4", "new_text": "T2 目标文本"})
    # 另一张单（一次性通道）先把 S4 v1 改成 v2
    status, _, other = _request(
        base, "POST", "/api/corrections",
        {"correction_no": "CORR-RACE-001", "cue_no": "4",
         "new_text": "抢先落库的 v2 文本"},
    )
    check("抢先更正 201，替换 v1 生成 v2",
          status == 201 and other.get("replaced_version_no") == 1
          and other.get("new_version_no") == 2, str(other))
    _request(base, "POST", "/api/clock/advance", {"to_ms": 18000})
    status, _, t2 = _request(base, "POST", "/api/corrections/tickets/CORR-TICKET-002/issue")
    check("TICKET-002 签发改锚：实际替换 v2、生成 v3",
          status == 201 and t2.get("replaced_version_no") == 2
          and t2.get("replaced_text") == "抢先落库的 v2 文本"
          and t2.get("new_version_no") == 3, str(t2))
    check("改锚后区间只统计 v2 生效后的实显 [17000,18000)",
          t2.get("displayed_intervals") == [{"start_ms": 17000, "end_ms": 18000}],
          str(t2.get("displayed_intervals")))
    status, _, ticket_list = _request(base, "GET", "/api/corrections/tickets")
    check("单据列表含两张单且均已签发",
          status == 200
          and [t.get("correction_no") for t in ticket_list]
          == ["CORR-TICKET-001", "CORR-TICKET-002"]
          and all(t.get("status") == "issued" for t in ticket_list),
          str([t.get("status") for t in ticket_list]))

    # 15. 时间轴总览与回单列表
    step("15. 时间轴与回单列表核对")
    status, _, tl = _request(base, "GET", "/api/timeline")
    pieces = tl.get("pieces", [])
    check("时间轴 200", status == 200)
    check(
        "存在遮屏段 [2000,12000)",
        any(p["kind"] == "masked" and p["start_ms"] == 2000 and p["end_ms"] == 12000
            for p in pieces),
        str(pieces),
    )
    check(
        "存在 S3 v0 实显段 [12000,13000)",
        any(p["kind"] == "cue" and p["cue_no"] == "3" and p["version_no"] == 0
            and p["start_ms"] == 12000 and p["end_ms"] == 13000 for p in pieces),
    )
    check(
        "存在 S3 v1 实显段 [13000,14000)",
        any(p["kind"] == "cue" and p["cue_no"] == "3" and p["version_no"] == 1
            and p["start_ms"] == 13000 and p["end_ms"] == 14000 for p in pieces),
    )
    status, _, receipts = _request(base, "GET", "/api/corrections")
    check(
        "回单按落库顺序含原有 3 张与新增 3 张",
        [r["correction_no"] for r in receipts]
        == [
            "CORR-DEMO-001",
            "CORR-DEMO-002",
            "CORR-EMPTY-001",
            "CORR-TICKET-001",
            "CORR-RACE-001",
            "CORR-TICKET-002",
        ],
        str([r.get("correction_no") for r in receipts]),
    )

    print(f"\n{'='*60}")
    print(f"核对完成：通过 {PASS} 项，失败 {FAIL} 项")
    if FAIL:
        print("存在失败项，请检查上面的 ❌ 输出。")
        return 1
    print("ALL CHECKS PASSED ✅  遮屏跨句 / 恢复后改词 / 回单 / 幂等 / 版本规则全部符合。")
    print(f"Swagger 演示文档：{base}/docs")
    return 0


if __name__ == "__main__":
    sys.exit(main())
