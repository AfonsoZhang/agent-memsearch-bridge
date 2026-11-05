#!/usr/bin/env python3
"""Antigravity (AGY) lifecycle hook adapter for MemSearch.

Bridges Antigravity hook events (SessionStart, PreInvocation, Stop) to the
installed MemSearch hook scripts and local maintenance/CI notice hooks without
modifying ~/.codex/hooks.json or ~/.local/share/memsearch/codex-plugin.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

MEMSEARCH_SHARE = Path.home() / ".local/share/memsearch"
CODEX_HOOKS_DIR = MEMSEARCH_SHARE / "codex-plugin/hooks"
CLEANUP_SCRIPT = MEMSEARCH_SHARE / "cleanup/run-if-due.sh"
UPDATE_NOTICE_SCRIPT = MEMSEARCH_SHARE / "local-hooks/update_notice.py"
# AGY gives SessionStart 30 seconds. Share one budget across project lookup
# and all subhooks, leaving time to serialize and deliver the result.
SESSION_START_BUDGET_SECONDS = 27.0

USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)


def ensure_user_path() -> dict[str, str]:
    env = dict(os.environ)
    parts = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    for candidate in (
        str(Path.home() / ".local/bin"),
        str(Path.home() / ".cargo/bin"),
        str(Path.home() / "bin"),
        "/usr/local/bin",
    ):
        if Path(candidate).is_dir() and candidate not in parts:
            parts.insert(0, candidate)
    env["PATH"] = os.pathsep.join(parts)
    return env


def read_hook_stdin() -> dict:
    if os.environ.get("MEMSEARCH_SKIP_HOOK_STDIN") == "1":
        return {}
    try:
        raw = sys.stdin.read()
        if not raw.strip():
            return {}
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def resolve_project_dir(payload: dict) -> Path:
    explicit = os.environ.get("MEMSEARCH_PROJECT_DIR")
    if explicit and Path(explicit).is_dir():
        project = Path(explicit).resolve()
    else:
        workspaces = payload.get("workspacePaths")
        if isinstance(workspaces, list) and workspaces and isinstance(workspaces[0], str) and Path(workspaces[0]).is_dir():
            project = Path(workspaces[0]).resolve()
        else:
            project = Path.cwd().resolve()

    try:
        res = subprocess.run(
            ["git", "-C", str(project), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip():
            git_root = Path(res.stdout.strip())
            if git_root.is_dir():
                project = git_root.resolve()
    except Exception:
        pass
    return project


def resolve_memsearch_dir(project_dir: Path) -> Path:
    explicit = os.environ.get("MEMSEARCH_DIR")
    if explicit:
        return Path(explicit).expanduser().resolve()
    return project_dir / ".memsearch"


def extract_user_request(raw_text: str) -> str:
    if not isinstance(raw_text, str):
        return ""
    match = USER_REQUEST_RE.search(raw_text)
    if match:
        return match.group(1).strip()
    return raw_text.strip()


def run_json_subhook(cmd: list[str], *, cwd: Path, stdin_obj: dict, env: dict[str, str], timeout: float) -> dict:
    try:
        res = subprocess.run(
            cmd,
            input=json.dumps(stdin_obj, ensure_ascii=False),
            capture_output=True,
            text=True,
            cwd=str(cwd),
            env=env,
            timeout=timeout,
            check=False,
        )
        out = (res.stdout or "").strip()
        if out:
            parsed = json.loads(out)
            if isinstance(parsed, dict):
                return parsed
    except Exception:
        pass
    return {}


def handle_session_start(payload: dict) -> dict:
    if os.environ.get("MEMSEARCH_DISABLE") == "1":
        return {}

    deadline = time.monotonic() + SESSION_START_BUDGET_SECONDS

    def remaining_timeout(limit: float) -> float:
        return max(0.0, min(limit, deadline - time.monotonic()))

    env = ensure_user_path()
    project_dir = resolve_project_dir(payload)
    env["MEMSEARCH_PROJECT_DIR"] = str(project_dir)

    session_start_sh = CODEX_HOOKS_DIR / "session-start.sh"
    codex_out = {}
    timeout = remaining_timeout(25)
    if session_start_sh.is_file() and timeout > 0:
        codex_out = run_json_subhook(
            ["bash", str(session_start_sh)],
            cwd=project_dir,
            stdin_obj={"cwd": str(project_dir)},
            env=env,
            timeout=timeout,
        )

    timeout = remaining_timeout(5)
    if CLEANUP_SCRIPT.is_file() and timeout > 0:
        try:
            subprocess.run(
                ["bash", str(CLEANUP_SCRIPT)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                cwd=str(project_dir),
                env=env,
                timeout=timeout,
                check=False,
            )
        except Exception:
            pass

    notice_out = {}
    timeout = remaining_timeout(5)
    if UPDATE_NOTICE_SCRIPT.is_file() and timeout > 0:
        notice_out = run_json_subhook(
            [sys.executable, str(UPDATE_NOTICE_SCRIPT), "agy"],
            cwd=project_dir,
            stdin_obj={"hook_event_name": "SessionStart"},
            env=env,
            timeout=timeout,
        )

    status_parts = []
    sys_msg = codex_out.get("systemMessage")
    if isinstance(sys_msg, str) and sys_msg.strip():
        status_parts.append(sys_msg.strip())

    notice_msg = notice_out.get("systemMessage")
    if isinstance(notice_msg, str) and notice_msg.strip():
        status_parts.append(notice_msg.strip())

    additional_context = ""
    hook_specific = codex_out.get("hookSpecificOutput")
    if isinstance(hook_specific, dict):
        ctx = hook_specific.get("additionalContext")
        if isinstance(ctx, str) and ctx.strip():
            additional_context = ctx.strip().replace("$memory-recall", "the memory-recall skill")

    if not status_parts and not additional_context:
        return {}

    step_obj: dict[str, object] = {
        "systemMessage": additional_context,
    }
    if status_parts:
        step_obj["metadata"] = {"user_markdown": "\n\n".join(status_parts)}

    return {"injectSteps": [{"systemMessage": step_obj}]}


def is_initial_user_turn_invocation(payload: dict) -> bool:
    """Return True only once per user prompt turn in a conversation."""
    invocation_num = payload.get("invocationNum")
    if isinstance(invocation_num, int) and invocation_num > 1:
        return False

    conv_id = str(payload.get("conversationId") or "").strip()
    raw_input = str(payload.get("lastUserInput") or "").strip()
    if conv_id and raw_input:
        state_dir = Path(os.environ.get("TMPDIR", "/tmp")) / f"memsearch-agy-{os.getuid()}"
        try:
            state_dir.mkdir(parents=True, exist_ok=True)
            marker = state_dir / f"{re.sub(r'[^A-Za-z0-9_.-]', '_', conv_id)}.turn"
            digest = hashlib.sha256(raw_input.encode("utf-8", errors="replace")).hexdigest()
            if marker.is_file() and marker.read_text(encoding="utf-8").strip() == digest:
                return False
            marker.write_text(digest, encoding="utf-8")
        except Exception:
            pass
    return True


def handle_pre_invocation(payload: dict) -> dict:
    if os.environ.get("MEMSEARCH_DISABLE") == "1":
        return {}

    # PreInvocation fires before every model call in a turn; only inject hints
    # once when the user submits a new message, not after tool calls.
    if not is_initial_user_turn_invocation(payload):
        return {}

    env = ensure_user_path()
    project_dir = resolve_project_dir(payload)
    prompt = extract_user_request(payload.get("lastUserInput", ""))

    inject_steps = []

    if UPDATE_NOTICE_SCRIPT.is_file():
        notice_out = run_json_subhook(
            [sys.executable, str(UPDATE_NOTICE_SCRIPT), "agy"],
            cwd=project_dir,
            stdin_obj={"hook_event_name": "UserPromptSubmit"},
            env=env,
            timeout=5,
        )
        notice_msg = notice_out.get("systemMessage")
        if isinstance(notice_msg, str) and notice_msg.strip():
            inject_steps.append(
                {
                    "systemMessage": {
                        "systemMessage": "",
                        "metadata": {"user_markdown": notice_msg.strip()},
                    }
                }
            )

    has_memsearch = bool(shutil.which("memsearch", path=env.get("PATH")) or shutil.which("uvx", path=env.get("PATH")))
    if has_memsearch and len(prompt) >= 10:
        inject_steps.append({"ephemeralMessage": "[memsearch] Recall available if needed"})

    if not inject_steps:
        return {}
    return {"injectSteps": inject_steps}


def parse_agy_transcript(transcript_path: Path) -> tuple[str, str, str]:
    """Return (user_question, last_assistant_msg, formatted_turn) from AGY transcript."""
    full_candidate = transcript_path.with_name("transcript_full.jsonl")
    source_path = full_candidate if full_candidate.is_file() else transcript_path
    if not source_path.is_file():
        return "", "", ""

    try:
        lines = source_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:
        return "", "", ""

    if len(lines) < 2:
        return "", "", ""

    records = []
    last_user_idx = None
    for idx, line in enumerate(lines):
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        records.append(obj)
        if obj.get("type") == "USER_INPUT":
            last_user_idx = len(records) - 1

    if last_user_idx is None:
        return "", "", ""

    turn_records = records[last_user_idx:]
    user_text = extract_user_request(turn_records[0].get("content", ""))
    user_question = user_text.splitlines()[0][:200].strip() if user_text else ""

    assistant_messages = []
    for rec in turn_records[1:]:
        if rec.get("type") == "PLANNER_RESPONSE":
            content = rec.get("content")
            if isinstance(content, str) and content.strip():
                assistant_messages.append(content.strip())

    last_msg = assistant_messages[-1] if assistant_messages else ""

    formatted_lines = ["=== Transcript of a conversation between User and Antigravity ==="]
    if user_text:
        formatted_lines.append(f"[User]: {user_text}")
    for msg in assistant_messages:
        formatted_lines.append(f"[Codex]: {msg}")

    formatted_turn = "\n".join(formatted_lines) if len(formatted_lines) > 1 else ""
    return user_question, last_msg, formatted_turn


def handle_stop(payload: dict) -> dict:
    allow = {"decision": "allow"}
    if os.environ.get("MEMSEARCH_DISABLE") == "1" or os.environ.get("MEMSEARCH_IN_STOP_WORKER") == "1":
        return allow

    reason = payload.get("terminationReason", "")
    if reason in {"USER_CANCELED", "ERROR"}:
        return allow

    env = ensure_user_path()
    project_dir = resolve_project_dir(payload)
    memsearch_dir = resolve_memsearch_dir(project_dir)
    memory_dir = memsearch_dir / "memory"
    memory_dir.mkdir(parents=True, exist_ok=True)

    today = time.strftime("%Y-%m-%d")
    now = time.strftime("%H:%M")
    memory_file = memory_dir / f"{today}.md"

    session_id = str(payload.get("conversationId") or "").strip()
    raw_transcript = str(payload.get("transcriptPath") or "").strip()
    transcript_path = Path(raw_transcript) if raw_transcript else None

    user_question = ""
    last_msg = ""
    parsed = ""
    if transcript_path is not None:
        user_question, last_msg, parsed = parse_agy_transcript(transcript_path)

    if not user_question:
        fallback_user = extract_user_request(payload.get("lastUserInput", ""))
        if fallback_user:
            user_question = fallback_user.splitlines()[0][:200].strip()

    if len(last_msg) > 4000:
        last_msg = last_msg[:4000] + "...(truncated)"

    content = ""
    if last_msg and user_question:
        content = (
            "=== Final exchange, authoritative for outcome ===\n"
            f"[User]: {user_question}\n"
            f"[Codex final]: {last_msg}"
        )
        if parsed:
            content += f"\n\n=== Additional conversation context ===\n{parsed}"
    elif last_msg:
        content = f"=== Final exchange, authoritative for outcome ===\n[Codex final]: {last_msg}"
        if parsed:
            content += f"\n\n=== Additional conversation context ===\n{parsed}"
    elif parsed:
        content = parsed
    elif user_question:
        content = f"[User]: {user_question}"
    else:
        return allow

    max_chars = int(os.environ.get("MEMSEARCH_SUMMARY_MAX_CHARS", "8000"))
    if len(content) > max_chars:
        content = content[:max_chars] + "...(truncated)"

    stop_sh = CODEX_HOOKS_DIR / "stop.sh"
    if not stop_sh.is_file():
        return allow

    try:
        fd, work_file = tempfile.mkstemp(prefix="memsearch-stop.", dir=os.environ.get("TMPDIR", "/tmp"))
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "now": now,
                    "memory_file": str(memory_file),
                    "session_id": session_id,
                    "transcript_path": raw_transcript,
                    "content": content,
                    "user_question": user_question,
                    "last_msg": last_msg,
                },
                f,
                ensure_ascii=False,
            )
        worker_env = dict(env)
        worker_env["MEMSEARCH_PROJECT_DIR"] = str(project_dir)
        worker_env["MEMSEARCH_SKIP_HOOK_STDIN"] = "1"
        subprocess.Popen(
            ["bash", str(stop_sh), "--worker", work_file],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            cwd=str(project_dir),
            env=worker_env,
            start_new_session=True,
            close_fds=True,
        )
    except Exception:
        pass

    return allow


def main() -> int:
    event = sys.argv[1] if len(sys.argv) > 1 else ""
    payload = read_hook_stdin()
    if event == "SessionStart":
        out = handle_session_start(payload)
    elif event == "PreInvocation":
        out = handle_pre_invocation(payload)
    elif event == "Stop":
        out = handle_stop(payload)
    else:
        out = {}
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
