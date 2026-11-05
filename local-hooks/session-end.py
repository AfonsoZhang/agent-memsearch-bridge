#!/usr/bin/env python3
"""Local Codex exit cleanup. Maintained manually; no marketplace dependency.

Only recorded MemSearch watch/index processes for the exact memory directory
are eligible. Never scan/kill global Milvus processes or launch maintenance.
The native Stop hook owns capture and maintenance.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys


def memory_dir(event: dict) -> Path:
    explicit = os.environ.get("MEMSEARCH_DIR")
    if explicit:
        return Path(explicit).expanduser().resolve() / "memory"
    candidates = [os.environ.get("MEMSEARCH_PROJECT_DIR"), event.get("cwd"), os.getcwd()]
    project = next(Path(p).resolve() for p in candidates if isinstance(p, str) and Path(p).is_dir())
    try:
        result = subprocess.run(
            ["git", "-C", str(project), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=1, check=False,
        )
        if result.returncode == 0:
            project = Path(result.stdout.strip())
    except (OSError, subprocess.TimeoutExpired):
        pass
    return project / ".memsearch" / "memory"


def remove_if_unchanged(path: Path, original: str) -> None:
    try:
        if path.read_text() == original:
            path.unlink()
    except (OSError, UnicodeError):
        pass


def stop_recorded(path: Path, operation: str, memory: Path) -> None:
    try:
        original = path.read_text()
        pid = int(original.strip())
    except (OSError, UnicodeError, ValueError):
        return
    if pid <= 1 or pid == os.getpid():
        return
    # pidfd prevents PID reuse between verification and signalling (Linux/WSL).
    try:
        fd = os.pidfd_open(pid)
    except ProcessLookupError:
        remove_if_unchanged(path, original)
        return
    except (OSError, AttributeError):
        return
    try:
        proc = Path("/proc") / str(pid)
        if proc.stat().st_uid != os.getuid():
            return
        argv = [os.fsdecode(arg) for arg in (proc / "cmdline").read_bytes().split(b"\0") if arg]
        matches = any(
            Path(argv[i]).name == "memsearch"
            and argv[i + 1] == operation
            and Path(argv[i + 2]).is_absolute()
            and Path(argv[i + 2]).resolve() == memory.resolve()
            for i in range(max(0, len(argv) - 2))
        )
        if not matches:
            return
        signal.pidfd_send_signal(fd, signal.SIGTERM)
        remove_if_unchanged(path, original)
    except ProcessLookupError:
        remove_if_unchanged(path, original)
    except (OSError, ValueError):
        pass
    finally:
        os.close(fd)


def main() -> None:
    if os.environ.get("MEMSEARCH_DISABLE") == "1" or os.environ.get("MEMSEARCH_NO_WATCH") == "1":
        return
    try:
        event = json.load(sys.stdin)
    except (ValueError, OSError):
        return
    if not isinstance(event, dict) or event.get("hook_event_name") != "SessionEnd":
        return
    memory = memory_dir(event)
    stop_recorded(memory.parent / ".watch.pid", "watch", memory)
    stop_recorded(memory.parent / ".index.pid", "index", memory)


if __name__ == "__main__":
    main()
    print("{}")
