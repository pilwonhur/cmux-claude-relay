#!/usr/bin/env python3
"""P3 시연: 실제 Claude Code로 동시 작업·대기열(T3, F3.4), 비대화형(T4), 중계 재시작(T8),
대화형으로 이어 열기(F6.6), 바인딩 확인(T6 준비)을 돌린다.

Discord 대신 가짜 교수님 메시지를 쓰고, Chris에게 가는 이벤트는 보내지 않고 화면에 출력한다.
상태 폴더는 임시 폴더다(실제 중계와 무관). 동시 작업 상한을 2로 둔다.
Mac mini에서 실행한다. Claude Code를 여러 세션(5분 안팎) 쓴다.

  python3 -I tests/demo_p3.py            # 끝나면 세션을 모두 닫는다
  python3 -I tests/demo_p3.py --keep     # 세션을 남긴다
"""

import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT))

from demo_p2 import Demo  # noqa: E402
from helpers import CH_A  # noqa: E402

from cmux_relay.config import BIN_FALLBACKS, OBSERVED_STATES, resolve_bin  # noqa: E402
from cmux_relay.handlers import Relay  # noqa: E402
from cmux_relay.ledger import AuditLog, Ledger  # noqa: E402
from cmux_relay.notify import Notifier  # noqa: E402

PRD_FILE = """# PRD: {name}
- 작업 폴더에 `{name}.txt`를 만들고 내용은 `{name}` 한 줄로 한다.
- `test_{name}.py`(unittest)로 그 내용을 검사하고 `python3 -m unittest -v`로 실제로 실행한다.
- 다른 파일은 만들지 않는다(worklog 제외). 질문하지 말고 바로 진행한다.
"""
PRD_READONLY = """# PRD: 줄 수 보고 (비대화형)
- 작업 폴더의 `data.txt`를 읽고 줄 수를 센다.
- 파일은 만들거나 고치지 않는다. 결과(줄 수)를 최종 보고의 변경 요약에 적는다.
"""


class P3Demo(Demo):
    def __init__(self, timeout):
        super().__init__(timeout)
        self.cfg.values["max_active_tasks"] = 2
        self.got = {}

    def tick(self):
        with self.relay.ledger.lock:
            for t in self.relay.ledger.list_tasks(OBSERVED_STATES):
                self.relay._reconcile(t)
            started = self.relay.dequeue()
        for e in self.deliver():
            self.got.setdefault(e["task_id"], []).append(e)
        return started

    def wait_for(self, tid, kinds, label, since=0):
        end = time.time() + self.timeout
        note = time.time() + 20
        while time.time() < end:
            self.tick()
            evs = [e for e in self.got.get(tid, [])[since:] if e["kind"] in kinds]
            if evs:
                return evs[-1]
            if time.time() >= note:
                print(f"   ({label}) 기다리는 중... {time.time() - self.t0:.0f}초")
                note += 20
            time.sleep(2)
        sys.exit(f"{self.timeout}초 안에 {label} 이벤트가 오지 않았습니다.")

    def restart_relay(self):
        """T8: a new relay process over the same state (the old one 'died')."""
        old = self.relay
        self.relay = Relay(self.cfg, Ledger(self.cfg.db_path), AuditLog(self.cfg.audit_path), self.sessions,
                           fetch_message=lambda ch, mid: self.msgs[mid])
        self.notifier = Notifier(self.relay, runner=self._chris)
        report = self.relay.recover()
        old.ledger.conn.close()
        return report

    def local(self, rtype, tid, body=None):
        return self.relay.handle({"type": rtype, "request_id": f"local:{rtype}-{time.time()}", "task_id": tid,
                                  "origin": {"kind": "local"}, "body": body or {}},
                                 {"pid": os.getpid(), "via_gateway": False, "in_task_session": False})

    def prompts(self, tid):
        spool = self.cfg.task_dir(tid) / "events.jsonl"
        return [json.loads(l).get("prompt", "")[:40] for l in spool.read_text().splitlines()
                if json.loads(l).get("label") == "UserPromptSubmit"]


def why(ev):
    """Verdict details, so a partial result can be read without the temp state."""
    e = ev.get("evidence") or {}
    return (f"판정 {ev.get('verdict_label')}, Claude 보고 {ev.get('claude_result_label')}, 이유 {ev.get('reasons')}, "
            f"시험 {e.get('tests')}, 검사 {e.get('checks_run')}회/실패 {e.get('checks_failed')}, "
            f"출력실패 {e.get('checks_output_failed')}, 폴더밖 {e.get('checks_outside')}, 바뀐 파일 {e.get('changed_files')}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", action="store_true")
    ap.add_argument("--timeout", type=int, default=300)
    args = ap.parse_args()
    if not os.path.isabs(resolve_bin(*BIN_FALLBACKS["cmux_bin"])):
        sys.exit("cmux 실행 파일을 찾지 못했습니다. Mac mini에서 실행하세요.")
    d = P3Demo(args.timeout)
    names = [d.cfg.session_name(f"DEV-000{i}") for i in range(1, 5)]
    left = [n for n in names if d.sessions.exists(n)]
    if left:
        shutil.rmtree(d.base, ignore_errors=True)
        sys.exit(f"이전 시연 세션이 남아 있습니다: {left}. 먼저 닫으세요.")
    ok = True
    tids = []
    try:
        def propose(name, prd_text, mode, folder):
            prd = d.base / f"PRD-{name}.md"
            prd.write_text(prd_text)
            work = d.base / folder
            work.mkdir(exist_ok=True)
            r = d.req("propose", body={"project": name, "prd_path": str(prd), "mode": mode, "recommended_path": str(work)})
            tid = r["result"]["task_id"]
            tids.append(tid)
            return tid, work

        a, wa = propose("alpha", PRD_FILE.format(name="alpha"), "interactive", "wa")
        b, wb = propose("beta", PRD_FILE.format(name="beta"), "interactive", "wb")
        c, wc = propose("count", PRD_READONLY, "noninteractive", "wc")
        (wc / "data.txt").write_text("하나\n둘\n셋\n넷\n다섯\n")
        states = {}
        for tid in (a, b, c):
            r = d.req("start", tid, body={"approval": {"channel_id": CH_A, "message_id": d.msg(f"{tid} 승인")}})
            states[tid] = r["result"]["state"] if r["ok"] else r["error"]["code"]
        print(f"1) 시작 요청 (상한 2): {a}={states[a]}, {b}={states[b]}, {c}={states[c]}")
        ok &= states == {a: "running", b: "running", c: "queued"}

        ra = d.wait_for(a, ("result", "question"), f"{a} 결과")
        print(f"2) {a} 결과: {why(ra) if ra['kind'] == 'result' else '질문 ' + str(ra.get('claude_message'))[:200]}")
        rc_started = d.wait_for(c, ("queue_started",), f"{c} 대기열 시작")
        print(f"3) {a}가 끝나 {c}가 대기열에서 시작됨 (모드 {rc_started['mode_label']})")
        rb = d.wait_for(b, ("result", "question"), f"{b} 결과")
        print(f"   {b} 결과: {why(rb) if rb['kind'] == 'result' else '질문 ' + str(rb.get('claude_message'))[:200]}")
        rc = d.wait_for(c, ("result",), f"{c} 비대화형 결과")
        print(f"4) {c} 비대화형 결과: {rc['verdict_label']}, exit {rc['exit_code']}, 오류 {rc['claude_error']}, "
              f"권한 거부 {rc['permission_denied']}")
        print(f"   {why(rc)}")
        out = json.loads((d.cfg.task_dir(c) / "result.json").read_text())
        print(f"   회수한 출력(result.json) 앞부분: {out.get('result', '')[:150]!r}")
        ok &= rc["exit_code"] == 0 and out.get("type") == "result"

        b_before = d.prompts(b)
        n_a = len(d.got.get(a, []))
        r = d.req("instruct", a, {"text": "alpha.txt 끝에 `alpha2` 한 줄을 더하고 시험도 맞게 고쳐 다시 실행해 주세요."},
                  content="alpha2 추가")
        print(f"5) {a}에만 후속 지시: ok={r['ok']} 확인={r['result'] and r['result']['input_confirmed']}")
        time.sleep(3)
        print("   중계 재시작(T8): 새 중계가 기록과 실제 세션을 대조")
        report = d.restart_relay()
        print(f"   대조 결과: {[(x['task_id'], x['before'], x['after']) for x in report]}")
        ra2 = d.wait_for(a, ("result", "question"), f"{a} 후속 결과", since=n_a)
        print(f"   {a} 후속 결과(재시작한 중계가 받음): {why(ra2) if ra2['kind'] == 'result' else '질문'}")
        b_after = d.prompts(b)
        print(f"6) {b}에 들어간 프롬프트 수: 지시 전 {len(b_before)}, 후 {len(b_after)} (T3: 같아야 함)")
        ok &= b_before == b_after

        v = d.local("verify", a)["result"]
        print(f"7) {a} 바인딩 확인: 같은 pane {v.get('same_pane')}, Claude 프로세스 {len(v['claude_processes'])}개, "
              f"접속 클라이언트 {len(v.get('attached_clients') or [])}개")
        ok &= v.get("same_pane") and len(v["claude_processes"]) == 1

        r = d.req("propose", body={"continue_from": c})
        e = r["result"]["task_id"] if r["ok"] else None
        if e:
            tids.append(e)
            r = d.req("start", e, body={"approval": {"channel_id": CH_A, "message_id": d.msg(f"{e} 승인")}})
            print(f"8) {c}를 대화형으로 이어 엶: {e} {r['result']['state_label'] if r['ok'] else r['error']}")
            n_e = len(d.got.get(e, []))
            time.sleep(3)
            d.tick()
            r = d.req("instruct", e, {"text": "앞에서 센 줄 수를 숫자 하나로만 다시 알려 주세요."}, content="줄 수 다시")
            print(f"   이어 연 세션에 지시: ok={r['ok']}")
            q = d.wait_for(e, ("result", "question"), f"{e} 응답", since=n_e)
            print(f"   Claude 답(같은 대화 기억): {(q.get('claude_message') or q.get('report') or '')[:80]!r}")
            same = d.relay.ledger.get_task(e)["data"]["claude_session_id"] == d.relay.ledger.get_task(c)["data"]["claude_session_id"]
            print(f"   같은 Claude 세션 ID: {same}")
            ok &= same and r["ok"]
        print(f"\n총 {time.time() - d.t0:.0f}초")
        print("시연 결과: " + ("모든 단계 통과" if ok else "확인할 단계 있음 (위 출력 참고)"))
    finally:
        if args.keep:
            print(f"\n세션을 남겼습니다: {[d.cfg.session_name(t) for t in tids]}\n임시 폴더: {d.base}")
        else:
            for t in tids:
                n = d.cfg.session_name(t)
                if d.sessions.exists(n):
                    d.sessions.close(n)
            shutil.rmtree(d.base, ignore_errors=True)
        d.relay.ledger.conn.close()


if __name__ == "__main__":
    main()
