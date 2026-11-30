"""Work-folder and PRD checks (F1.5–F1.7)."""

from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path

# Too broad or system locations (F1.6). Compared after realpath.
_DENY_EXACT = {"/", "/Users", "/Volumes", "/private", "/tmp", "/private/tmp", "/var", "/private/var"}
_DENY_PREFIX = (
    "/System",
    "/usr",
    "/bin",
    "/sbin",
    "/etc",
    "/private/etc",
    "/Library",
    "/Applications",
    "/opt/homebrew",
    "/cores",
    "/dev",
)


def sha256_file(path: Path, max_bytes: int) -> str:
    size = path.stat().st_size
    if size > max_bytes:
        raise ValueError(f"PRD 파일이 너무 큽니다 ({size} bytes > {max_bytes})")
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def check_prd(prd_path: str, max_bytes: int) -> dict:
    """Return {ok, path, realpath, sha256, problems}."""
    problems: list[str] = []
    out: dict = {"path": prd_path, "realpath": None, "sha256": None}
    if not isinstance(prd_path, str) or not prd_path:
        problems.append("PRD 경로가 비어 있음")
    elif not os.path.isabs(prd_path):
        problems.append("PRD 경로가 절대 경로가 아님")
    else:
        p = Path(prd_path)
        if not p.exists():
            problems.append("PRD 파일이 없음")
        elif not p.is_file():
            problems.append("PRD 경로가 파일이 아님")
        else:
            out["realpath"] = os.path.realpath(p)
            try:
                out["sha256"] = sha256_file(Path(out["realpath"]), max_bytes)
            except (OSError, ValueError) as e:
                problems.append(str(e))
    out["problems"] = problems
    out["ok"] = not problems
    return out


def _git(path: str, *args: str) -> str | None:
    try:
        r = subprocess.run(
            ["git", "-C", path, *args], capture_output=True, text=True, timeout=10
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def git_info(path: str) -> dict | None:
    top = _git(path, "rev-parse", "--show-toplevel")
    if top is None:
        return None
    status = _git(path, "status", "--porcelain") or ""
    return {
        "toplevel": os.path.realpath(top),
        "branch": _git(path, "branch", "--show-current") or None,
        "head": _git(path, "rev-parse", "HEAD"),
        "uncommitted_changes": len([l for l in status.splitlines() if l.strip()]),
    }


def check_workdir(path: str, state_dir: Path, create_dir: bool = False) -> dict:
    """Return {ok, path, realpath, exists, will_create, git, problems}."""
    problems: list[str] = []
    out: dict = {"path": path, "realpath": None, "exists": False, "will_create": False, "git": None}
    if not isinstance(path, str) or not path:
        problems.append("경로가 비어 있음")
    elif not os.path.isabs(path):
        problems.append("절대 경로가 아님")
    else:
        p = Path(path)
        if p.exists():
            out["exists"] = True
            real = os.path.realpath(p)
            out["realpath"] = real
            if not os.path.isdir(real):
                problems.append("폴더가 아님")
            elif not (os.access(real, os.R_OK) and os.access(real, os.W_OK) and os.access(real, os.X_OK)):
                problems.append("읽기·쓰기 권한이 없음")
            problems.extend(_deny_reasons(real, state_dir))
            if not problems:
                out["git"] = git_info(real)
        else:
            parent = os.path.realpath(p.parent)
            if not create_dir:
                problems.append("폴더가 없음 (새로 만들려면 생성 여부를 승인 항목에 포함해야 함)")
            elif not os.path.isdir(parent):
                problems.append("상위 폴더가 없음")
            else:
                out["will_create"] = True
                out["realpath"] = os.path.join(parent, p.name)
                problems.extend(_deny_reasons(out["realpath"], state_dir))
    out["problems"] = problems
    out["ok"] = not problems
    return out


def _deny_reasons(real: str, state_dir: Path) -> list[str]:
    reasons = []
    home = os.path.realpath(Path.home())
    if real in _DENY_EXACT or real == home:
        reasons.append("지나치게 넓은 경로")
    elif any(real == d or real.startswith(d + "/") for d in _DENY_PREFIX):
        reasons.append("시스템 폴더")
    state_real = os.path.realpath(state_dir)
    if real == state_real or real.startswith(state_real + "/"):
        reasons.append("중계 상태 폴더")
    for hidden in (".ssh", ".gnupg", ".claude", ".openclaw", ".cmux"):
        hp = os.path.join(home, hidden)
        if real == hp or real.startswith(hp + "/"):
            reasons.append("설정·자격증명 폴더")
    return reasons


def repo_key(check: dict) -> str | None:
    """Identity used for same-repository conflict checks (F3.2)."""
    if check.get("git") and check["git"].get("toplevel"):
        return check["git"]["toplevel"]
    return check.get("realpath")
