"""relayd: Unix socket server (one JSON request/response per connection)."""

from __future__ import annotations

import argparse
import hmac
import json
import os
import secrets
import signal
import socket
import socketserver
import sys
import threading
import time

from . import __version__
from .config import OBSERVED_STATES, Config, ensure_state_dir, load_config
from .handlers import Relay
from .ledger import AuditLog, Ledger
from .notify import Notifier
from .peer import ancestry, peer_pid, process_table, process_cwd
from .sessions import LocalTmux

MAX_REQUEST_BYTES = 1 << 20


def build_relay(cfg: Config, **kw) -> Relay:
    ensure_state_dir(cfg)
    sessions = LocalTmux(cfg["cmux_bin"], cfg["tmux_bin"], cfg["local_tmux_socket"])
    return Relay(cfg, Ledger(cfg.db_path), AuditLog(cfg.audit_path, cfg.get("audit_max_bytes")), sessions, **kw)


def read_token(cfg: Config) -> str:
    return cfg.token_path.read_text(encoding="utf-8").strip()


def identify_caller(conn: socket.socket, relay: Relay) -> dict:
    pid = peer_pid(conn)
    if pid is None:
        return {"pid": None, "in_task_session": None, "via_gateway": False}
    table = process_table()
    chain = ancestry(pid, table)
    task_server = relay.sessions.server_pid()
    pattern = relay.cfg["gateway_cmd_pattern"]
    return {
        "pid": pid,
        "in_task_session": bool(task_server) and any(p == task_server for p, _ in chain),
        "via_gateway": any(pattern in cmd for _, cmd in chain),
        "cwd": process_cwd(pid),
        # Observation for V12/D12 (which assistant called?); not used to authorize.
        "chain": [f"{p} {cmd[:200]}" for p, cmd in chain[:8]],
    }


class _Handler(socketserver.StreamRequestHandler):
    def handle(self):
        relay: Relay = self.server.relay  # type: ignore[attr-defined]
        token: str = self.server.token  # type: ignore[attr-defined]
        line = self.rfile.readline(MAX_REQUEST_BYTES + 1)
        if not line.strip():
            return
        try:
            msg = json.loads(line)
        except ValueError:
            return self._reply({"ok": False, "error": {"code": "BAD_REQUEST", "message": "JSON이 아닙니다."}})
        req = msg.get("request") if isinstance(msg, dict) else None
        if not isinstance(msg, dict) or not hmac.compare_digest(str(msg.get("token", "")), token):
            relay.audit.write("auth_rejected", reason="token")
            return self._reply({"ok": False, "request_id": (req or {}).get("request_id"),
                                "error": {"code": "UNAUTHORIZED", "message": "호출자를 확인할 수 없습니다."}})
        caller = identify_caller(self.connection, relay)
        if caller["pid"] is None or caller["in_task_session"]:
            relay.audit.write("auth_rejected", reason="task_session" if caller["in_task_session"] else "no_peer",
                              caller=caller)
            return self._reply({"ok": False, "request_id": (req or {}).get("request_id"),
                                "error": {"code": "UNAUTHORIZED",
                                          "message": "작업 세션 안에서 온 요청이거나 호출자를 확인할 수 없습니다."}})
        client = msg.get("client")
        if isinstance(client, dict) and len(json.dumps(client, ensure_ascii=False)) <= 8000:
            caller["client_reported"] = client  # self-reported, audit only
        self._reply(relay.handle(req or {}, caller))

    def _reply(self, obj):
        try:
            self.wfile.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
        except (BrokenPipeError, ConnectionResetError):
            pass


class _Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def _watcher(relay: Relay, stop: threading.Event, interval: float = 2.0):
    last_housekeeping = 0.0
    while not stop.wait(interval):
        try:
            with relay.ledger.lock:
                for t in relay.ledger.list_tasks(OBSERVED_STATES):
                    relay._reconcile(t)
                relay.dequeue()  # P3: start queued work when a slot frees (F3.4)
                if time.time() - last_housekeeping > 60:
                    last_housekeeping = time.time()
                    relay.housekeeping()  # F8.3 stale-session notice
        except Exception as e:  # keep watching
            relay.audit.write("watcher_error", error=repr(e))


def serve(cfg: Config) -> None:
    # cmux terminal not required (2026-11-30): cmux local-tmux works from SSH/tmux too.
    if not (os.path.isabs(cfg["cmux_bin"]) and os.access(cfg["cmux_bin"], os.X_OK)):
        sys.exit(f"cmux 실행 파일을 찾지 못했습니다 ({cfg['cmux_bin']}). config.json에 cmux_bin을 적으세요.")
    os.umask(0o077)
    relay = build_relay(cfg)
    if not cfg.token_path.exists():
        sys.exit(f"토큰이 없습니다. 먼저 `relayd init`을 실행하세요: {cfg.token_path}")
    if not cfg["professor_discord_id"]:
        sys.exit("config.json에 professor_discord_id가 없습니다.")
    sock_path = str(cfg.socket_path)
    if os.path.exists(sock_path):
        probe = socket.socket(socket.AF_UNIX)
        try:
            probe.connect(sock_path)
            sys.exit("다른 relayd가 이미 실행 중입니다.")
        except OSError:
            os.unlink(sock_path)
        finally:
            probe.close()
    server = _Server(sock_path, _Handler)
    os.chmod(sock_path, 0o600)
    server.relay = relay  # type: ignore[attr-defined]
    server.token = read_token(cfg)  # type: ignore[attr-defined]
    report = relay.recover()
    print(f"relayd {__version__} listening on {sock_path} (recovered {len(report)} active tasks)", flush=True)
    stop = threading.Event()
    threading.Thread(target=_watcher, args=(relay, stop), daemon=True).start()
    if cfg.get("deliver_events"):
        # Events go to Chris one at a time, outside the ledger lock (a Chris turn takes ~10-60 s).
        threading.Thread(target=Notifier(relay).loop, args=(stop,), daemon=True).start()

    def _shutdown(signum, frame):
        relay.audit.write("relay_stop", signal=signum)
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, _shutdown)
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        stop.set()
        server.server_close()
        try:
            os.unlink(sock_path)
        except OSError:
            pass


def init(cfg: Config, professor_id: str | None, quiet: bool = False) -> None:
    os.umask(0o077)
    ensure_state_dir(cfg)
    if not cfg.token_path.exists():
        fd = os.open(cfg.token_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_urlsafe(32))
    cfg_file = cfg.state_dir / "config.json"
    values = json.loads(cfg_file.read_text()) if cfg_file.exists() else {}
    if professor_id:
        values["professor_discord_id"] = professor_id
    fd = os.open(cfg_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(values, f, indent=1)
    if not quiet:
        print(f"state dir: {cfg.state_dir}\ntoken: {cfg.token_path}\nconfig: {cfg_file}")


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(prog="relayd")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_init = sub.add_parser("init", help="상태 폴더·토큰·설정 생성")
    p_init.add_argument("--professor-id", help="교수님 Discord 계정 ID")
    sub.add_parser("serve", help="중계 서버 실행 (cmux 탭, tmux 창, SSH 어디서나)")
    args = ap.parse_args(argv)
    cfg = load_config()
    if args.cmd == "init":
        init(cfg, args.professor_id)
    elif args.cmd == "serve":
        serve(cfg)


if __name__ == "__main__":
    main()
