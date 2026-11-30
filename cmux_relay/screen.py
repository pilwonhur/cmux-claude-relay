"""Reading Claude Code's input area from a captured pane (internal evidence only, F5.2).

Measured on Claude Code 2.1.332 (2026-11-30), 80x24 detached pane:
- The input box sits between the last two rules of '─'. Its first line starts
  with '❯' + NBSP. Text after it is a draft, except Claude's own suggestion,
  which is drawn dim (SGR 2) and disappears when typing starts.
- While a turn runs, the line under the box ends with 'esc to interrupt'.
- Esc fires no hook; the transcript then shows 'Interrupted'.
Screen text is never forwarded to Discord.
"""

from __future__ import annotations

import re

_SGR = re.compile(r"\x1b\[[0-9;:?]*[ -/]*[@-~]")
_DIM = re.compile(r"\x1b\[2m.*?(?:\x1b\[(?:0|22)?m|$)", re.S)
PROMPT = "❯"


def plain(s: str) -> str:
    return _SGR.sub("", s)


def _is_rule(line: str) -> bool:
    t = line.strip()
    return len(t) >= 20 and set(t) <= {"─"}


def parse(raw: str) -> dict:
    lines = raw.split("\n")
    flat = [plain(l) for l in lines]
    rules = [i for i, l in enumerate(flat) if _is_rule(l)]
    out = {"box": False, "draft": "", "busy": False, "interrupted": False}
    if len(rules) < 2:
        out["busy"] = any("esc to interrupt" in l for l in flat[-4:])
        return out
    a, b = rules[-2], rules[-1]
    out["busy"] = "esc to interrupt" in " ".join(flat[b + 1:])
    out["interrupted"] = any("Interrupted" in l for l in flat[max(0, a - 6):a])
    box = lines[a + 1:b]
    if not box:
        return out
    first = plain(_DIM.sub("", box[0]))
    if not first.startswith(PROMPT):
        return out  # something else (a dialog) owns the bottom of the screen
    out["box"] = True
    parts = [first[len(PROMPT):].lstrip("\xa0 ")]
    parts += [plain(_DIM.sub("", l)) for l in box[1:]]
    out["draft"] = "\n".join(p.rstrip().replace("\xa0", " ") for p in parts).strip()
    return out
