"""cmux Claude Code relay (PRD v0.3, phase P1).

Chris (OpenClaw) -> relayctl -> Unix socket -> relayd (started inside cmux)
-> cmux local-tmux task session -> launcher -> Claude Code.
"""

__version__ = "0.3.0-p3"
