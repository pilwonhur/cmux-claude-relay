#!/usr/bin/env python3
"""P2 시연: 실제 Claude Code로 질문 → 답변 → 결과(증거 판정) → 후속 지시 → 중지 →
직접 입력(암묵 전환) → 복귀 → 정리를 돌린다.

Discord 대신 가짜 교수님 메시지를 쓰고, Chris에게 가는 이벤트는 실제로 보내지 않고
Chris가 받을 내용을 화면에 출력한다. 상태 폴더도 임시 폴더다(실제 중계와 무관).
Mac mini에서 실행한다(cmux 탭, tmux 창, SSH 셸 모두 가능). Claude Code를 여러 턴(5분 안팎) 쓴다.

  python3 -I tests/demo_p2.py            # 끝나면 세션을 닫는다(정리 요청으로)
  python3 -I tests/demo_p2.py --keep     # 정리 단계를 건너뛰고 세션을 남긴다
"""

import argparse
import json
import os
import shutil
import subprocess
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
from cmux_relay.notify import Notifier  # noqa: E402
from cmux_relay.sessions import LocalTmux, utf8_env  # noqa: E402

PRD = """# PRD: 인사 파일
- 작업 폴더에 인사 문구 파일 하나와 그 파일을 검사하는 unittest 시험 파일(test_greeting.py) 하나를 만든다.
- 인사 문구는 `안녕하세요` 한 줄이다.
- 인사 파일의 이름은 이 PRD에 정하지 않았다. 만들기 전에 반드시 교수님께 물어서 정한다.
- 시험은 `python3 -m unittest -v`로 실제로 실행한다.
- 다른 파일은 만들지 않는다(worklog 제외).
"""


class Demo:
    def __init__(self, timeout):
        self.timeout = timeout
        self.base = Path(tempfile.mkdtemp(prefix="relay-p2demo-"))
        self.cfg = make_config(self.base / "state", start_confirm_timeout_s=60, stall_minutes=30)
        self.msgs = {}
        self.sessions = LocalTmux(self.cfg["cmux_bin"], self.cfg["tmux_bin"], self.cfg["local_tmux_socket"])
        self.relay = Relay(self.cfg, Ledger(self.cfg.db_path), AuditLog(self.cfg.audit_path), self.sessions,
                           fetch_message=lambda ch, mid: self.msgs[mid])
        self.notifier = Notifier(self.relay, runner=self._chris)
        self.t0 = time.time()

    # --- stand-ins for Discord and Chris
    def msg(self, content):
        ts = time.time()
        mid = snowflake(ts)
        self.msgs[mid] = {"id": mid, "channel_id": CH_A, "author": {"id": PROF}, "content": content,
                          "timestamp": iso(ts), "edited_timestamp": None}
        return mid

    def req(self, rtype, tid=None, body=None, content="요청"):
        mid = self.msg(content)
        r = {"type": rtype, "request_id": f"discord:{mid}", "body": body or {},
             "origin": {"kind": "discord", "channel_id": CH_A, "message_id": mid, "author_id": PROF}}
        if tid:
            r["task_id"] = tid
        return self.relay.handle(r, {"pid": os.getpid(), "via_gateway": True, "in_task_session": False})

    def _chris(self, argv, **kw):
        if argv[1] == "agent":
            text = Path(argv[argv.index("--message-file") + 1]).read_text()
            data = json.loads(text[text.index("```json") + 7:text.rindex("```")])
            self.delivered.append(data)

        class R:
            returncode = 0
            stdout = json.dumps({"status": "ok", "result": {"payloads": []},
                                 "deliveryStatus": {"status": "suppressed", "reason": "no_visible_payload"}})
            stderr = ""
        return R()

    def deliver(self):
        self.delivered = []
        self.notifier.tick()
        return self.delivered

    # --- waiting
    def wait_event(self, tid, kinds, label):
        end = time.time() + self.timeout
        note = time.time() + 20
        while time.time() < end:
            with self.relay.ledger.lock:
                self.relay._reconcile(self.relay.ledger.get_task(tid))
            got = [e for e in self.deliver() if e["kind"] in kinds]
            if got:
                return got[-1]
            if time.time() >= note:
                print(f"   ({label}) Claude 작업 중... {time.time() - self.t0:.0f}초")
                note += 20
            time.sleep(2)
        sys.exit(f"{self.timeout}초 안에 {label} 이벤트가 오지 않았습니다.")

    def wait_idle(self, tid, timeout=180):
        end = time.time() + timeout
        while time.time() < end:
            with self.relay.ledger.lock:
                t = self.relay._reconcile(self.relay.ledger.get_task(tid))
            if not t["data"].get("turn_active"):
                return t
            time.sleep(2)
        return t


def show(title, data, keys):
    print(f"   [Chris가 받는 {title}] " + ", ".join(f"{k}={json.dumps(data.get(k), ensure_ascii=False)[:160]}" for k in keys))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", action="store_true", help="정리 단계를 건너뛰고 세션을 남김")
    ap.add_argument("--timeout", type=int, default=300)
    args = ap.parse_args()
    if not os.path.isabs(resolve_bin(*BIN_FALLBACKS["cmux_bin"])):
        sys.exit("cmux 실행 파일을 찾지 못했습니다. Mac mini에서 실행하세요.")
    d = Demo(args.timeout)
    name = d.cfg.session_name("DEV-0001")
    if d.sessions.exists(name):
        shutil.rmtree(d.base, ignore_errors=True)
        sys.exit(f"이전 시연 세션 {name}이 남아 있습니다. 먼저 닫으세요:\n  {d.cfg['cmux_bin']} local-tmux close {name}")
    prd = d.base / "PRD.md"
    prd.write_text(PRD)
    work = d.base / "work"
    work.mkdir()
    ok = True
    try:
        tid = d.req("propose", body={"project": "p2demo", "prd_path": str(prd), "mode": "interactive",
                                     "recommended_path": str(work)})["result"]["task_id"]
        r = d.req("start", tid, body={"approval": {"channel_id": CH_A, "message_id": d.msg(f"{tid} 승인")}})
        if not r["ok"]:
            sys.exit(f"시작 실패: {r['error']}")
        print(f"1) 시작: {r['result']['state_label']}, 세션 {name}")
        print(f"   보기: {d.cfg['cmux_bin']} local-tmux attach {name}")

        q = d.wait_event(tid, ("question",), "질문")
        print(f"2) 질문 이벤트: {q['question_id']} (제목 표시 {q['question_marked']})")
        show("질문", q, ("claude_message", "auto_answer_allowed"))
        r = d.req("answer", tid, {"question_id": q["question_id"], "text": "인사 파일 이름은 greeting.txt로 해 주세요."},
                  content="greeting.txt로")
        print(f"3) 답변 전달: ok={r['ok']} 확인={r['result'] and r['result']['input_confirmed']} "
              f"질문 상태={r['result'] and r['result']['question_state']}")
        ok &= bool(r["ok"] and r["result"]["input_confirmed"])

        res = d.wait_event(tid, ("result", "question"), "결과")
        if res["kind"] == "question":
            print(f"   (Claude가 다시 물음: {res['claude_message'][:200]!r})")
            ok = False
        else:
            print(f"4) 결과 이벤트: 판정 상한 {res['verdict_label']}, Claude 보고 {res['claude_result_label']}, "
                  f"불일치 {res['mismatch']}")
            show("증거", res["evidence"], ("tests", "checks_run", "checks_failed", "changed_files", "changed_files_basis"))
            ok &= res["verdict"] in ("success", "partial")
        print(f"   greeting.txt: {(work / 'greeting.txt').read_text()!r}" if (work / "greeting.txt").exists()
              else "   greeting.txt 없음")

        r = d.req("instruct", tid, {"text": "greeting.txt 문구 끝에 느낌표를 붙이고, 시험도 맞게 고쳐 다시 실행해 주세요."},
                  content="느낌표 붙여")
        print(f"5) 후속 지시: ok={r['ok']} 확인={r['result'] and r['result']['input_confirmed']} 회차={r['result'] and r['result']['round']}")
        res = d.wait_event(tid, ("result", "question"), "후속 결과")
        print(f"   결과: {res.get('verdict_label') or '질문'} / greeting.txt={(work / 'greeting.txt').read_text()!r}")

        r = d.req("instruct", tid, {"text": "Bash로 python3 -c 'import time; time.sleep(90)' 를 실행해 주세요."},
                  content="오래 걸리는 명령")
        time.sleep(15)
        r = d.req("stop", tid, content=f"{tid} 멈춰")
        print(f"6) 중지: ok={r['ok']} stopped={r['result'] and r['result']['stopped']} "
              f"세션 남음={d.sessions.exists(name)} 상태={r['result'] and r['result']['state_label']}")
        ok &= bool(r["ok"] and r["result"]["stopped"])

        # The professor types into the session directly (cmux/tmux), as in T5.
        sock = d.cfg["local_tmux_socket"]
        tm = [d.cfg["tmux_bin"], "-S", sock]
        subprocess.run(tm + ["send-keys", "-t", f"={name}:", "-l", "지금까지 만든 파일 이름만 한 줄로 알려줘"], env=utf8_env())
        time.sleep(0.5)
        subprocess.run(tm + ["send-keys", "-t", f"={name}:", "Enter"], env=utf8_env())
        time.sleep(4)
        t = d.wait_idle(tid)
        print(f"7) 직접 입력 감지: 소유권={t['data'].get('ownership')} (전환 경로 {t['data'].get('ownership_via')})")
        ok &= t["data"].get("ownership") == "human"
        r = d.req("instruct", tid, {"text": "x"})
        print(f"   직접 조작 중 지시 → {r['error']['code'] if not r['ok'] else 'ok(잘못됨)'}")
        r = d.req("release", tid, content="다시 맡아")
        cur = (r["result"] or {}).get("current") or {}
        print(f"8) 복귀: ok={r['ok']} 현재 단계={cur.get('phase')} 새 질문={cur.get('question_id')}")
        if cur.get("claude_message"):
            print(f"   Claude 마지막 말: {cur['claude_message'][:120]!r}")

        if not args.keep:
            mid = d.msg(f"{tid} 세션 정리해")
            r = d.req("cleanup", tid, {"approval": {"channel_id": CH_A, "message_id": mid}})
            if not r["ok"] and r["error"]["code"] == "CONFIRM_REQUIRED":
                print(f"9) 정리 전 확인 항목: {r['error']['warnings']}")
                time.sleep(1)
                mid = d.msg(f"{tid} 그래도 정리해")
                r = d.req("cleanup", tid, {"approval": {"channel_id": CH_A, "message_id": mid}, "confirm_warnings": True})
            print(f"   정리: ok={r['ok']} 상태={r['result'] and r['result']['state_label']} 세션 남음={d.sessions.exists(name)}")
        labels = [json.loads(l)["label"] for l in (d.cfg.task_dir(tid) / "events.jsonl").read_text().splitlines()]
        print(f"   훅 이벤트 수: {len(labels)}, 총 {time.time() - d.t0:.0f}초")
        print("\n시연 결과: " + ("모든 단계 통과" if ok else "확인할 단계 있음 (위 출력 참고)"))
    finally:
        if args.keep:
            print(f"\n세션을 남겼습니다: cmux local-tmux attach {name}\n닫기: {d.cfg['cmux_bin']} local-tmux close {name}\n임시 폴더: {d.base}")
        else:
            if d.sessions.exists(name):
                d.sessions.close(name)
            shutil.rmtree(d.base, ignore_errors=True)
        d.relay.ledger.conn.close()


if __name__ == "__main__":
    main()
