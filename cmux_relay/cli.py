"""relayctl: the only command Chris calls. Request JSON goes in on stdin.

  relayctl request --file req.json     # Chris: full envelope (see docs/chris-guide.md)
  relayctl request < request.json      # same, from stdin
  relayctl ping | list | status [DEV-0001]   # local checks by the professor
  relayctl takeover|release|stop DEV-0001    # local direct control (F6.2), stop (F8.1)
  relayctl cleanup DEV-0001 [--confirm]      # close the task session (F8.2)
  relayctl verify DEV-0001                   # binding check: pane, Claude process count, clients (T6)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import sys
import uuid

from .config import load_config

TIMEOUT_S = 120
_SECRETISH = re.compile(r"TOKEN|SECRET|KEY|PASS|AUTH|CRED", re.IGNORECASE)


def client_info() -> dict:
    """Self-reported caller context, recorded for observation only (PRD §14 V12:
    does OpenClaw exec say which assistant is calling?). Never used to authorize.
    Values of secret-looking variables are not sent."""
    env = {k: ("<hidden>" if _SECRETISH.search(k) else v[:300])
           for k, v in os.environ.items() if k.startswith("OPENCLAW_")}
    try:
        cwd = os.getcwd()
    except OSError:
        cwd = None
    return {"cwd": cwd, "openclaw_env": env}


def send(request: dict, cfg=None) -> dict:
    cfg = cfg or load_config()
    try:
        token = cfg.token_path.read_text(encoding="utf-8").strip()
    except OSError:
        return {"ok": False, "error": {"code": "RELAY_UNAVAILABLE", "message": "중계 토큰을 읽을 수 없습니다."}}
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(TIMEOUT_S)
    try:
        s.connect(str(cfg.socket_path))
    except OSError:
        s.close()
        return {"ok": False, "request_id": request.get("request_id"),
                "error": {"code": "RELAY_UNAVAILABLE", "message": "중계 미실행, Mac mini에서 relayd 시작 필요"}}
    try:
        s.sendall((json.dumps({"token": token, "request": request, "client": client_info()},
                          ensure_ascii=False) + "\n").encode("utf-8"))
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    except OSError as e:
        return {"ok": False, "request_id": request.get("request_id"),
                "error": {"code": "RELAY_UNAVAILABLE", "message": f"중계 응답 없음: {e}"}}
    finally:
        s.close()
    try:
        return json.loads(buf)
    except ValueError:
        return {"ok": False, "error": {"code": "RELAY_UNAVAILABLE", "message": "중계 응답을 해석할 수 없습니다."}}


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(prog="relayctl")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_req = sub.add_parser("request", help="요청 JSON을 보냄 (Chris용). 기본은 표준 입력")
    p_req.add_argument("--file", help="요청 JSON 파일 경로")
    sub.add_parser("ping")
    sub.add_parser("list")
    p_status = sub.add_parser("status")
    p_status.add_argument("task_id", nargs="?")
    for cmd, help_text in (("takeover", "직접 조작으로 전환 (중계 입력 멈춤)"), ("release", "자동 조작으로 복귀"),
                           ("stop", "진행 중인 Claude 턴만 중지 (세션은 남음)")):
        sub.add_parser(cmd, help=help_text).add_argument("task_id")
    sub.add_parser("verify", help="세션 바인딩 확인: pane, Claude 프로세스 수, 접속한 클라이언트").add_argument("task_id")
    p_clean = sub.add_parser("cleanup", help="작업 세션 닫기")
    p_clean.add_argument("task_id")
    p_clean.add_argument("--confirm", action="store_true", help="열린 질문·미커밋 변경 경고를 확인하고 닫기")
    args = ap.parse_args(argv)

    if args.cmd == "request":
        try:
            if args.file:
                with open(args.file, encoding="utf-8") as f:
                    request = json.load(f)
            else:
                request = json.load(sys.stdin)
        except (OSError, ValueError):
            print(json.dumps({"ok": False, "error": {"code": "BAD_REQUEST", "message": "요청 JSON을 읽을 수 없습니다."}},
                             ensure_ascii=False))
            sys.exit(1)
    else:
        request = {"type": args.cmd, "request_id": f"local:{uuid.uuid4()}", "origin": {"kind": "local"}}
        if getattr(args, "task_id", None):
            request["task_id"] = args.task_id
        if args.cmd == "cleanup":
            request["body"] = {"confirm_warnings": bool(args.confirm)}
    resp = send(request)
    print(json.dumps(resp, ensure_ascii=False, indent=1))
    sys.exit(0 if resp.get("ok") else 1)


if __name__ == "__main__":
    main()
