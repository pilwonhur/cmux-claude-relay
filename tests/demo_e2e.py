#!/usr/bin/env python3
"""P1 시연: 실제 Claude Code로 '제안 → 승인 → 전용 세션 시작 → 같은 세션 조회'를 돌린다.

Discord 대신 가짜 승인 메시지를 쓰고, 상태 폴더도 임시 폴더를 쓴다(실제 중계 상태와 무관).
Mac mini에서 실행한다(cmux 탭, tmux 창, SSH 셸 모두 가능). Claude Code 한 턴(작은 파일 하나 만들기)을
실제로 쓴다.

  python3 -I tests/demo_e2e.py            # 끝나면 세션을 닫는다
  python3 -I tests/demo_e2e.py --keep     # 세션을 남겨 `cmux local-tmux attach relaytest-DEV-0001`로 볼 수 있다
"""

import argparse
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT))

from helpers import CH_A, PROF, iso, make_config, snowflake  # noqa: E402

from cmux_relay.config import BIN_FALLBACKS, resolve_bin  # noqa: E402
from cmux_relay.handlers import Relay  # noqa: E402
from cmux_relay.ledger import AuditLog, Ledger  # noqa: E402
from cmux_relay.sessions import LocalTmux  # noqa: E402


def wait_for_turn(relay, tid, timeout, t0, *, note_every=15.0, poll=2.0, log=print):
    """Fold hook records in (what relayd's watcher does every 2 s) until Claude's
    first turn ends, the task leaves `running`, or the timeout passes."""
    end = time.time() + timeout
    next_note = time.time() + note_every
    while True:
        with relay.ledger.lock:
            task = relay._reconcile(relay.ledger.get_task(tid))
        if task["state"] != "running" or any(e["kind"] == "turn_end" for e in relay.ledger.list_events(tid)):
            return task
        if time.time() >= end:
            log(f"   {timeout}초 안에 Claude 턴이 끝나지 않았습니다.")
            return task
        if time.time() >= next_note:
            log(f"   Claude 작업 중... {time.time() - t0:.0f}초")
            next_note += note_every
        time.sleep(poll)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", action="store_true", help="끝난 뒤 tmux 세션을 닫지 않음")
    ap.add_argument("--timeout", type=int, default=300)
    args = ap.parse_args()
    if not os.path.isabs(resolve_bin(*BIN_FALLBACKS["cmux_bin"])):
        sys.exit("cmux 실행 파일을 찾지 못했습니다. Mac mini에서 실행하세요.")

    base = Path(tempfile.mkdtemp(prefix="relay-demo-"))
    cfg = make_config(base / "state", start_confirm_timeout_s=60)
    msgs = {}

    def msg(content):
        ts = time.time()
        mid = snowflake(ts)
        msgs[mid] = {"id": mid, "channel_id": CH_A, "author": {"id": PROF}, "content": content,
                     "timestamp": iso(ts), "edited_timestamp": None}
        return mid

    sessions = LocalTmux(cfg["cmux_bin"], cfg["tmux_bin"], cfg["local_tmux_socket"])
    close_cmd = f"{cfg['cmux_bin']} local-tmux close"
    first = cfg.session_name("DEV-0001")  # every demo uses a fresh state, so the first task is DEV-0001
    if sessions.exists(first):
        shutil.rmtree(base, ignore_errors=True)
        sys.exit(f"이전 시연 세션 {first}이 남아 있습니다. 먼저 닫으세요:\n  {close_cmd} {first}")
    relay = Relay(cfg, Ledger(cfg.db_path), AuditLog(cfg.audit_path), sessions,
                  fetch_message=lambda ch, mid: msgs[mid])
    caller = {"pid": os.getpid(), "via_gateway": True, "in_task_session": False}

    def req(rtype, task_id=None, body=None):
        mid = msg("요청")
        r = {"type": rtype, "request_id": f"discord:{mid}", "body": body or {},
             "origin": {"kind": "discord", "channel_id": CH_A, "message_id": mid, "author_id": PROF}}
        if task_id:
            r["task_id"] = task_id
        return relay.handle(r, caller)

    prd = base / "PRD.md"
    prd.write_text("# PRD\n작업 폴더에 hello.txt 파일을 만들고 내용은 `hello` 한 줄로 한다. 그 밖의 일은 하지 않는다.\n")
    work = base / "work"
    work.mkdir()

    r = req("propose", body={"project": "demo", "prd_path": str(prd), "mode": "interactive",
                             "recommended_path": str(work)})
    tid = r["result"]["task_id"]
    name = cfg.session_name(tid)
    print(f"1) 제안: {tid}, 상태 {r['result']['state_label']}, 세션 있음? {sessions.exists(name)}")

    t0 = time.time()
    r = req("start", tid, body={"approval": {"channel_id": CH_A, "message_id": msg(f"{tid} 승인")}})
    if not r["ok"]:
        relay.ledger.conn.close()
        shutil.rmtree(base, ignore_errors=True)
        sys.exit(f"시작 실패: {r['error']}")
    print(f"2) 시작: 상태 {r['result']['state_label']} ({time.time() - t0:.1f}초), tmux 세션 {r['result']['tmux_session']}")
    print(f"   접속: {r['result']['attach']['cmux']}")
    print("   Claude가 작업하는 동안 기다립니다 (보통 1분 안팎).")
    try:
        wait_for_turn(relay, tid, args.timeout, t0)
        st = req("status", tid)["result"]
        print(f"3) 조회: 상태 {st['state_label']}, 세션 {st['tmux_session']}, 경로 {st['path']}")
        hello = work / "hello.txt"
        print(f"4) 결과 파일: {hello.read_text()!r}" if hello.exists() else "4) 결과 파일 없음")
        ends = [e for e in relay.ledger.list_events(tid) if e["kind"] == "turn_end"]
        if ends:
            last = ends[-1]["payload"].get("last_assistant_message") or ""
            tail = last[last.find("## 최종 보고"):] if "## 최종 보고" in last else last[-400:]
            print("5) Claude 마지막 보고:\n" + tail)
        labels = [json.loads(l)["label"] for l in (cfg.task_dir(tid) / "events.jsonl").read_text().splitlines()]
        print(f"   훅 이벤트: {', '.join(labels)}")
    finally:
        if args.keep:
            print(f"\n세션을 남겼습니다.")
            print(f"  보기(cmux 또는 tmux 창): cmux local-tmux attach {name}")
            print(f"  보기(tmux 밖 SSH 셸): tmux -S ~/.cmux/local-tmux/server.sock attach -t {name}")
            print(f"  닫기: {close_cmd} {name}")
            print(f"임시 폴더: {base}")
        else:
            sessions.close(name)
            shutil.rmtree(base, ignore_errors=True)
            print(f"\n세션 {name}을 닫고 임시 폴더를 지웠습니다.")
        relay.ledger.conn.close()


if __name__ == "__main__":
    main()
