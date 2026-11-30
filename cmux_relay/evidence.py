"""Result evidence and Claude message parsing (F5.3, F7.1–F7.3).

Everything here stays inside the relay. Chris gets only the summary that
`summarize` returns: counts, failed test names and the verdict cap (§5.7).
Commands, output and file names are never forwarded.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess

VERDICT_ORDER = {"failure": 0, "partial": 1, "success": 2}
VERDICT_LABELS = {"success": "성공", "partial": "부분 완료", "failure": "실패"}

_REPORT_HEAD = re.compile(r"^\s{0,3}#{1,4}\s*최종\s*보고\s*$", re.M)
_QUESTION_HEAD = re.compile(r"^\s{0,3}#{1,4}\s*질문\b[^\n]*$", re.M)
_RESULT_LINE = re.compile(r"결과\s*[:：]\s*([^\n]*)")
_RESULT_WORDS = (("부분 완료", "partial"), ("부분완료", "partial"), ("성공", "success"), ("실패", "failure"))


# ---------------------------------------------------------------- messages
def report_section(text: str | None) -> str | None:
    """The last '## 최종 보고' section (initial prompt template, F7.4)."""
    if not text:
        return None
    heads = list(_REPORT_HEAD.finditer(text))
    if not heads:
        return None
    return text[heads[-1].start():].strip()[:3000]


def reported_result(section: str | None) -> str | None:
    """'- 결과: 성공' -> 'success'. An unfilled template ('성공 | 부분 완료 | 실패') is None."""
    if not section:
        return None
    m = _RESULT_LINE.search(section)
    if not m:
        return None
    value = m.group(1)
    found = []
    for word, code in _RESULT_WORDS:
        if word in value:
            found.append(code)
            value = value.replace(word, "")
    found = set(found)
    return found.pop() if len(found) == 1 else None


def question_section(text: str | None) -> str | None:
    if not text:
        return None
    heads = list(_QUESTION_HEAD.finditer(text))
    if not heads:
        return None
    return text[heads[-1].start():].strip()[:3000]


def turn_text_from_transcript(path: str | None, max_bytes: int = 4 << 20) -> str | None:
    """All assistant text of the last turn (Stop's last_assistant_message is only the
    final text block; the report may come before a trailing worklog step)."""
    if not path or not os.path.isfile(path):
        return None
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            f.seek(max(0, size - max_bytes))
            data = f.read().decode("utf-8", "replace")
    except OSError:
        return None
    texts: list[str] = []
    for line in reversed(data.splitlines()):
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        msg = rec.get("message") if isinstance(rec, dict) else None
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if rec.get("type") == "user":
            if isinstance(content, str) or (isinstance(content, list) and any(
                    isinstance(c, dict) and c.get("type") == "text" for c in content)):
                break  # the prompt that started this turn
            continue
        if rec.get("type") == "assistant" and isinstance(content, list):
            for c in reversed(content):
                if isinstance(c, dict) and c.get("type") == "text" and c.get("text"):
                    texts.append(c["text"])
    return "\n\n".join(reversed(texts)) or None


def _last_heading(rx: re.Pattern, text: str) -> int:
    ms = list(rx.finditer(text))
    return ms[-1].start() if ms else -1


def classify_turn(last_message: str | None, transcript_path: str | None = None) -> dict:
    """A finished turn is a final result (has the report) or a question (anything else:
    an interactive Claude that stops is waiting for input). `explicit` is False when the
    message has neither heading, which F5.3 treats as ambiguous. When both headings
    appear, the later one decides."""
    text = last_message or ""
    src = text
    if _last_heading(_REPORT_HEAD, text) < 0 and _last_heading(_QUESTION_HEAD, text) < 0:
        src = turn_text_from_transcript(transcript_path) or text
    r, q = _last_heading(_REPORT_HEAD, src), _last_heading(_QUESTION_HEAD, src)
    if r >= 0 and r > q:
        report = src[r:].strip()[:3000]
        return {"kind": "result", "report": report, "claude_result": reported_result(report)}
    if q >= 0:
        return {"kind": "question", "question": src[q:].strip()[:3000], "explicit": True}
    return {"kind": "question", "question": text.strip()[-2500:], "explicit": False}


# ------------------------------------------------------------------ checks
_CHECK_RE = re.compile(
    r"("
    r"pytest|py\.test|tox|nox|jest|vitest|mocha|rspec|phpunit|ctest|mypy|tsc|ruff\s+check|"
    r"node\s+--test|deno\s+test|"
    r"python[0-9.]*(?:\s+-[A-Za-z]+)*\s+-m\s+(?:pytest|unittest)|"
    r"python[0-9.]*(?:\s+-[A-Za-z]+)*\s+\S*test\S*\.py|"
    r"(?:(?:ba)?sh\s+)?\S*tests?[\w-]*\.sh|"
    r"(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?(?:test|build|check|lint|typecheck)|"
    r"cargo\s+(?:test|build|check|clippy)|go\s+(?:test|build|vet)|"
    r"make(?:\s+(?:test|check|build|all))?|cmake\s+--build|"
    r"(?:\./)?gradlew?\s+(?:test|build|check)|mvn\s+(?:test|verify|package)|"
    r"swift\s+(?:test|build)|xcodebuild|dotnet\s+(?:test|build)"
    r")(?![\w-])"
)
_PREFIX = re.compile(r"^(?:(?:[A-Za-z_]\w*=\S*|env|time|nice|uv\s+run|poetry\s+run|pipenv\s+run|npx|bunx|"
                     r"timeout\s+\d+[smh]?)\s+)*")


_SEPARATORS = {";", "&&", "||", "|", "&", ";;", "|&"}
_ASSIGN = re.compile(r"^([A-Za-z_]\w*)=(.*)$", re.S)
_VAR = re.compile(r"\$(?:\{([A-Za-z_]\w*)\}|([A-Za-z_]\w*))")
_HEREDOC_OP = re.compile(r"<<(-?)[ \t]*(?:'([^']*)'|\"([^\"]*)\"|\\?([A-Za-z_][\w.-]*))")
# Words that can precede a command in a compound statement (`if pytest; then make; fi`).
_LEAD_WORDS = {"if", "then", "else", "elif", "do", "while", "until", "!", "{", "exec", "command"}


_OPS = ("&&", "||", ";;", "|&", ">>", "<<", ">&", "&>", "<&", "<>", ">|")


def _split_ops(tok: str) -> list[str]:
    """shlex glues adjacent operator characters (`));` from `$((1<<2));`): split them back."""
    if not tok or any(c not in "();<>|&" for c in tok):
        return [tok]
    out, i = [], 0
    while i < len(tok):
        if tok[i:i + 2] in _OPS:
            out.append(tok[i:i + 2])
            i += 2
        else:
            out.append(tok[i])
            i += 1
    return out


def _scan(line: str, quote: str | None) -> tuple[str | None, bool, list]:
    """Scan one physical line, given the quote open at its start. Returns the quote still
    open at its end, whether it ends with a line continuation, and the heredocs it opens
    as (strip_tabs, delimiter). Comments and quoted text are not looked into."""
    docs = []
    i, n = 0, len(line)
    while i < n:
        c = line[i]
        if quote == "'":
            if c == "'":
                quote = None
            i += 1
            continue
        if c == "\\":
            if i == n - 1:
                return quote, quote is None, docs
            i += 2
            continue
        if quote == '"':
            if c == '"':
                quote = None
            i += 1
            continue
        if c in "'\"":
            quote = c
        elif c == "#" and (i == 0 or line[i - 1] in " \t;&|("):
            break
        elif line.startswith("<<<", i):  # here-string, not a heredoc
            i += 3
            continue
        elif line.startswith("<<", i):
            m = _HEREDOC_OP.match(line, i)
            if m:
                docs.append((m.group(1) == "-", m.group(2) or m.group(3) or m.group(4)))
                i = m.end()
                continue
            i += 2
            continue
        i += 1
    return quote, False, docs


def command_lines(cmd: str) -> list[str]:
    """The command lines of a Bash tool command, which runs as one shell script: heredoc
    bodies dropped, backslash continuations and multi-line quoted strings joined."""
    out: list[str] = []
    docs: list = []
    pending: str | None = None
    quote = None
    for line in cmd.splitlines():
        if docs:
            tabs, word = docs[0]
            if (line.lstrip("\t") if tabs else line) == word:
                docs.pop(0)
            continue
        text = line if pending is None else pending + line
        quote, cont, opened = _scan(line, quote)
        docs.extend(opened)
        if quote is not None:
            pending = text + "\n"
        elif cont:
            pending = text[:-1] + " "
        else:
            pending = None
            out.append(text)
    if pending is not None:
        out.append(pending)
    return out


def _expand(word: str, env: dict) -> str | None:
    """Expand ~ and $VAR/${VAR} from assignments seen earlier in the command.
    None when something cannot be known statically ($(...), unknown variables)."""
    if "$(" in word or "`" in word:
        return None
    if word == "~" or word.startswith("~/"):
        word = os.path.expanduser("~") + word[1:]
    missing = False

    def rep(m):
        nonlocal missing
        name = m.group(1) or m.group(2)
        if name in env:
            return env[name]
        missing = True
        return ""
    out = _VAR.sub(rep, word)
    return None if missing or "$" in out else out


def _family(text: str) -> str | None:
    m = _CHECK_RE.match(_PREFIX.sub("", text))
    if not m:
        return None
    key = re.sub(r"\s+", " ", m.group(1))
    return re.sub(r"^python[0-9.]*(?: -[A-Za-z]+)*", "python", key)


def find_check(cmd: str | None, start: str | None) -> tuple[str, str | None] | None:
    """(family, directory) of the first test/build command in a Bash tool command, or None.
    Only command positions count: not heredoc bodies, quoted text or comments. Follows
    `cd`/`pushd`, plain `VAR=value` and subshells across lines (one shell runs them all).
    The directory is None when it cannot be known statically."""
    if not cmd or not cmd.strip():
        return None
    env = {"HOME": os.path.expanduser("~")}
    cwd: str | None = start
    stack: list[str | None] = []

    def simple(words: list[str]) -> str | None:
        """Apply one simple command; its check family if it is one."""
        nonlocal cwd
        rest = list(words)
        while rest and rest[0] in _LEAD_WORDS:
            rest.pop(0)
        while rest and _ASSIGN.match(rest[0]):
            name, value = _ASSIGN.match(rest[0]).groups()
            if len(rest) == 1:  # VAR=value on its own sets a shell variable
                value = _expand(value, env)
                env[name] = "$UNKNOWN" if value is None else value
            rest.pop(0)
        if not rest:
            return None
        if rest[0] in ("cd", "pushd"):
            args = [a for a in rest[1:] if not a.startswith("-") or a == "-"]
            target = args[0] if args else "~"
            t = None if target == "-" else _expand(target, {**env, "PWD": cwd or ""})
            cwd = None if t is None or "$UNKNOWN" in t or (cwd is None and not os.path.isabs(t)) \
                else os.path.normpath(os.path.join(cwd or "/", t))
            return None
        return _family(" ".join(rest))

    for line in command_lines(cmd):
        try:
            lex = shlex.shlex(line, posix=True, punctuation_chars=True)
            lex.whitespace_split = True
            lex.commenters = ""  # comments were removed by the scan; '#' inside words is literal
            tokens = [t for tok in lex for t in _split_ops(tok)]
        except ValueError:
            continue  # unbalanced quoting: nothing on this line is trusted as a command
        words: list[str] = []
        for tok in tokens + [";"]:
            if tok in _SEPARATORS or tok in ("(", ")"):
                key = simple(words) if words else None
                if key:
                    return key, cwd
                words = []
                if tok == "(":
                    stack.append(cwd)
                elif tok == ")" and stack:
                    cwd = stack.pop()
            else:
                words.append(tok)
    return None


def check_key(cmd: str | None) -> str | None:
    """Test/build command family ('pytest', 'python -m unittest', ...) or None."""
    found = find_check(cmd, "/")
    return found[0] if found else None


def check_dir(cmd: str | None, start: str) -> str | None:
    """Directory in which the first check command runs (None if not knowable)."""
    found = find_check(cmd, start)
    return found[1] if found else start


def _inside(path: str | None, root: str) -> bool:
    if not path:
        return False
    p, r = os.path.realpath(path), os.path.realpath(root)
    return p == r or p.startswith(r.rstrip(os.sep) + os.sep)


_COUNT_LINE = re.compile(r"(\d+)\s+(passed|failed)", re.I)


def parse_tests(text: str | None) -> dict | None:
    t = text or ""
    res = None
    ran = list(re.finditer(r"Ran (\d+) tests? in", t))
    if ran:  # unittest
        total = int(ran[-1].group(1))
        tail = t[ran[-1].end():]
        m = re.search(r"FAILED \(([^)]*)\)", tail) or re.search(r"\bOK \(([^)]*)\)", tail)
        counts = {k: int(v) for k, v in re.findall(r"([\w ]+?)=(\d+)", m.group(1))} if m else {}
        counts = {k.strip(): v for k, v in counts.items()}
        failed = counts.get("failures", 0) + counts.get("errors", 0) + counts.get("unexpected successes", 0)
        not_run = counts.get("skipped", 0) + counts.get("expected failures", 0)
        res = {"passed": max(total - failed - not_run, 0), "failed": failed}
    else:  # pytest / jest / vitest / cargo summary line
        lines = [l for l in t.splitlines() if _COUNT_LINE.search(l)]
        if lines:
            line = lines[-1]
            passed = sum(int(n) for n, w in _COUNT_LINE.findall(line) if w.lower() == "passed")
            failed = sum(int(n) for n, w in _COUNT_LINE.findall(line) if w.lower() == "failed")
            failed += sum(int(n) for n in re.findall(r"(\d+)\s+errors?\b", line))
            res = {"passed": passed, "failed": failed}
    names: list[str] = []
    names += re.findall(r"^FAILED (\S*(?:::|\.py)\S*)", t, re.M)  # pytest, not unittest's "FAILED (failures=1)"
    for name, where in re.findall(r"^(?:FAIL|ERROR): (\S+) \(([^)]+)\)", t, re.M):
        names.append(where if "." in where else name)
    names += re.findall(r"^--- FAIL: (\S+)", t, re.M)
    names += [n.strip() for n in re.findall(r"^\s*[✕×] (.+?)(?:\s+\(\d+\s*ms\))?$", t, re.M)]
    if res is None and not names:
        return None
    seen = []
    for n in names:
        n = n[:120]
        if n not in seen:
            seen.append(n)
    return {**(res or {"passed": None, "failed": None}), "failed_names": seen[:10]}


# ------------------------------------------------------------- summarize
def _git(cwd: str, *args: str) -> str | None:
    try:
        r = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout if r.returncode == 0 else None


_SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", ".mypy_cache", ".pytest_cache", ".tox"}


def _modified_since(root: str, since: float, limit: int = 20000) -> int | None:
    """Files under root modified at or after `since` (non-git folders). None if too big."""
    n = seen = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
        for name in filenames:
            seen += 1
            if seen > limit:
                return None
            try:
                if os.lstat(os.path.join(dirpath, name)).st_mtime >= since:
                    n += 1
            except OSError:
                continue
    return n


def changed_files(git_base: dict | None, cwd: str | None, edit_paths: list[str],
                  since: float | None = None) -> tuple[int | None, str | None]:
    if git_base and git_base.get("toplevel") and cwd:
        names: set[str] = set()
        if git_base.get("head"):
            out = _git(cwd, "diff", "--name-only", git_base["head"])
            if out is None:
                return None, None
            names |= {l for l in out.splitlines() if l.strip()}
        status = _git(cwd, "status", "--porcelain", "--untracked-files=all")
        if status is None:
            return None, None
        for l in status.splitlines():
            if l[:2] in ("??", "A ", "AM") or not git_base.get("head"):
                names.add(l[3:])
        return len(names), "git"
    # Not git: Claude often writes files through Bash, so edit-tool records undercount.
    if cwd and since and os.path.isdir(cwd):
        n = _modified_since(cwd, since - 1)
        if n is not None:
            return n, "mtime"
    uniq = {p for p in edit_paths if p}
    return (len(uniq), "edit_tools") if uniq else (None, None)


def summarize(runs: list[dict], edit_paths: list[str], git_base: dict | None, cwd: str | None,
              since: float | None = None) -> dict:
    """runs: chronological Bash records {cmd, failed, output}. The latest run of each
    check family decides (a failing narrow run followed by a passing full run passes).
    A last run whose exit status was 0 but whose output reports failures (a pipe or
    `; echo` hid the status, or a deliberate negative check) caps the verdict at partial."""
    last: dict[str, dict] = {}
    n_checks = n_outside = 0
    for r in runs:
        key = check_key(r.get("cmd"))
        if key:
            # A run in another folder (e.g. a deliberately broken copy in a scratch
            # directory, used to show the tests catch mistakes) says nothing about the
            # work folder, so it does not decide the verdict.
            if cwd and not _inside(check_dir(r.get("cmd"), r.get("cwd") or cwd), cwd):
                n_outside += 1
                continue
            n_checks += 1
            last[key] = r
    failed_keys = [k for k, r in last.items() if r.get("failed")]
    masked_keys = []
    tests = None
    names: list[str] = []
    for k, r in last.items():
        pt = parse_tests(r.get("output"))
        if not pt:
            continue
        if pt.get("passed") is not None:
            tests = tests or {"passed": 0, "failed": 0}
            tests["passed"] += pt["passed"]
            tests["failed"] += pt["failed"]
        if not r.get("failed") and (pt.get("failed") or pt["failed_names"]):
            masked_keys.append(k)
        if r.get("failed") or k in masked_keys:
            names += pt["failed_names"]
    changed, basis = changed_files(git_base, cwd, edit_paths, since)
    reasons = []
    if failed_keys:
        cap = "failure"
        reasons.append(f"마지막 검사 실행이 실패함 ({len(failed_keys)}종)")
    elif masked_keys:
        cap = "partial"
        reasons.append("마지막 시험 출력에 실패가 있으나 종료 코드는 0 (파이프·echo로 가려졌거나 일부러 실패시킨 확인용 실행일 수 있음)")
    elif not n_checks:
        cap = "partial"
        reasons.append("테스트·빌드 실행 기록 없음")
    else:
        cap = "success"
    if git_base and git_base.get("uncommitted_changes"):
        reasons.append(f"작업 시작 때 이미 커밋되지 않은 변경 {git_base['uncommitted_changes']}건이 있었음(바뀐 파일 수에 섞일 수 있음)")
    return {
        "checks_run": n_checks,
        "check_kinds": len(last),
        "checks_failed": len(failed_keys),
        "checks_output_failed": len(masked_keys),
        "checks_outside": n_outside,
        "tests": tests,
        "failed_tests": names[:10],
        "changed_files": changed,
        "changed_files_basis": basis,
        "verdict_cap": cap,
        "reasons": reasons,
    }


def combine(evidence: dict, claude_result: str | None) -> dict:
    """Verdict = the lower of evidence and Claude's own result (F7.3). Chris may lower
    it further but not raise it (§5.7)."""
    cap = evidence["verdict_cap"]
    reasons = list(evidence.get("reasons") or [])
    if claude_result is None:
        if VERDICT_ORDER[cap] > VERDICT_ORDER["partial"]:
            cap = "partial"
        reasons.append("Claude 최종 보고에 결과 표기가 없거나 애매함")
    elif VERDICT_ORDER[claude_result] < VERDICT_ORDER[cap]:
        cap = claude_result
    mismatch = claude_result is not None and VERDICT_ORDER[claude_result] > VERDICT_ORDER[evidence["verdict_cap"]]
    if mismatch:
        reasons.append(f"Claude는 '{VERDICT_LABELS[claude_result]}'로 보고했지만 증거 기준은 "
                       f"'{VERDICT_LABELS[evidence['verdict_cap']]}'")
    return {"verdict": cap, "verdict_label": VERDICT_LABELS[cap], "claude_result": claude_result,
            "claude_result_label": VERDICT_LABELS.get(claude_result), "mismatch": mismatch, "reasons": reasons}
