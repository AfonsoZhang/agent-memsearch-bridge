#!/usr/bin/env python3
"""Verify the local MemSearch integration without upgrading or changing settings.

Usage: verify-memsearch [--json] [--codex-root DIR] [--claude-root DIR]
Exit 0: checks passed. Exit 1: incompatible behavior. Exit 2: setup/check error.
Model calls and maintenance are replaced with local stubs. Journals are created
only in a temporary directory. No live database is opened or reindexed.
"""
from __future__ import annotations

import argparse
import ast
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

BASE = Path.home() / ".local/share/memsearch"
EXPECTED = {
    "codex": {"SessionStart": (False, 30), "UserPromptSubmit": (False, 10),
              "Stop": (False, 30), "SessionEnd": (False, 3)},
    "claude": {"SessionStart": (False, 10), "UserPromptSubmit": (False, 15),
               "Stop": (True, 120), "SessionEnd": (True, 10)},
}
CONFIG_KEYS = ["embedding.provider", "plugins.codex.summarize.enabled",
               "plugins.codex.summarize.provider", "plugins.codex.summarize.model",
               "plugins.claude-code.summarize.enabled", "plugins.claude-code.summarize.provider",
               "plugins.claude-code.summarize.model"]


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def command(argv, *, env=None, cwd=None, data=None, timeout=20):
    result = subprocess.run([str(x) for x in argv], env=env, cwd=cwd, input=data,
                            capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        raise AssertionError(f"{Path(str(argv[0])).name} exited {result.returncode}")
    return result.stdout


def load(path):
    return json.loads(Path(path).read_text())


def handlers(document):
    return {event: [hook for entry in entries for hook in entry.get("hooks", [])]
            for event, entries in document["hooks"].items()}


def script_in(hook):
    args = shlex.split(hook.get("command", ""))
    require(len(args) == 2 and args[0] in {"bash", "python3"},
            "Hook command shape changed; inspect it before executing")
    return args[1]


def summary_timeouts(path):
    source = Path(path).read_text()
    values = re.findall(r"\btimeout\s+(\d+)", source)
    values += re.findall(r"alarm shift; exec @ARGV['\"]\s+(\d+)", source)
    return sorted(set(map(int, values)))


@dataclass
class Context:
    codex: Path
    claude: Path
    codex_hooks: dict
    claude_hooks: dict
    exit_hook: Path
    cli: str
    config: dict
    versions: dict
    expected_claude_timeout: int


class Fixture:
    def __init__(self, directory, ctx):
        self.root = Path(directory)
        self.project = self.root / "project"
        self.memory = self.project / ".memsearch"
        self.bin = self.root / "bin"
        self.project.mkdir()
        self.bin.mkdir()
        self.calls = self.root / "calls.jsonl"
        self.done = self.root / "maintenance-done"
        self.config = dict(ctx.config)
        self.config.update({"milvus.uri": str(self.memory / "milvus.db"),
                            "milvus.collection": "isolated_verification", "prompts.summarize": ""})
        self.env = dict(os.environ)
        # Keep all directories common.sh may prepend already present after our
        # stubs. No HOME/CODEX_HOME or persistent configuration is changed.
        path_parts = [str(self.bin), str(Path.home()/".local/bin"),
                      str(Path.home()/".cargo/bin"), str(Path.home()/"bin"),
                      "/usr/local/bin", "/usr/bin", "/bin"]
        self.env.update(PATH=":".join(path_parts), MEMSEARCH_DIR=str(self.memory),
                        MEMSEARCH_PROJECT_DIR=str(self.project), CLAUDE_PROJECT_DIR=str(self.project),
                        MEMSEARCH_NO_WATCH="1", MEMSEARCH_DISABLE="", MEMSEARCH_IN_STOP_WORKER="",
                        MEMSEARCH_SKIP_HOOK_STDIN="0", TMPDIR=str(self.root),
                        VERIFY_CALLS=str(self.calls), VERIFY_DONE=str(self.done),
                        VERIFY_PYTHON=sys.executable, PYTHONDONTWRITEBYTECODE="1")
        self.sync_config()
        stub = '''#!{python}
import json,os,sys
from pathlib import Path
name=Path(sys.argv[0]).name
args=sys.argv[1:]
def log(kind):
 with open(os.environ['VERIFY_CALLS'],'a') as f:
  f.write(json.dumps({{'command':name,'kind':kind,'args':args}})+'\\n')
if name=='memsearch':
 if len(args)>=3 and args[:2]==['config','get']:
  print(json.loads(os.environ['VERIFY_CONFIG']).get(args[2],''));sys.exit(0)
 log('forbidden');sys.exit(91)
if name=='codex':
 log('model');sys.exit(92)
if name=='claude':
 if args==['--help']:
  print('Synthetic Claude command');sys.exit(0)
 log('model')
 prompt=sys.stdin.read()
 assert 'isolated-marker' in prompt
 assert os.environ.get('MEMSEARCH_DISABLE')=='1'
 assert os.environ.get('MEMSEARCH_NO_WATCH')=='1'
 assert os.environ.get('CLAUDECODE')==''
 print('- Claude Code saved the isolated-marker summary.');sys.exit(0)
if name=='timeout':
 log('timeout');os.execv('/usr/bin/timeout',['/usr/bin/timeout',*args])
if name=='pgrep':
 # Never inspect or signal real backend processes during a cleanup test.
 if 'milvus_lite/lib/milvus' in ' '.join(args):
  print(os.environ.get('VERIFY_BACKEND_PID',''))
  sys.exit(0)
 sys.exit(1)
log('forbidden');sys.exit(93)
'''.format(python=sys.executable)
        for name in ["memsearch", "codex", "claude", "timeout", "pgrep"]:
            self.executable(name, stub)
        self.executable("python3", '''#!/bin/sh
case "$1" in
  */maintenance-runner.py) printf 'done\\n' > "$VERIFY_DONE"; exit 0 ;;
esac
exec "$VERIFY_PYTHON" "$@"
''')

    def executable(self, name, source):
        path = self.bin / name
        path.write_text(source)
        path.chmod(0o755)

    def sync_config(self):
        self.env["VERIFY_CONFIG"] = json.dumps(self.config)

    def recorded_calls(self):
        return [json.loads(line) for line in self.calls.read_text().splitlines()] if self.calls.exists() else []

    def journal(self):
        files = list((self.memory / "memory").glob("*.md"))
        require(len(files) == 1, "Expected one isolated journal")
        return files[0].read_text(encoding="utf-8")


def check_configuration(ctx):
    require(ctx.config["embedding.provider"] == "onnx", "Embedding provider changed from local ONNX")
    require(ctx.config["plugins.codex.summarize.enabled"] == "false", "Codex model summaries were enabled")
    require(ctx.config["plugins.claude-code.summarize.enabled"] == "true", "Claude summaries were disabled")
    require(ctx.config["plugins.claude-code.summarize.provider"] in {"", "native"},
            "Claude summary provider changed")
    require(ctx.config["plugins.claude-code.summarize.model"] in {"", "haiku"},
            "Claude summary model changed from the Haiku default")
    command([ctx.cli, "config", "get", "milvus.collection", "--default-collection", "verification_probe"])
    return "CLI configuration interface works; Codex summaries off, Claude Haiku summaries on"


def check_hooks(ctx):
    selected = {}
    for event, hooks in handlers(ctx.codex_hooks).items():
        relevant = [hook for hook in hooks if "memsearch" in hook.get("command", "")
                    and "/cleanup/" not in hook.get("command", "")
                    and str(BASE / "local-hooks/update_notice.py") not in hook.get("command", "")]
        if relevant:
            selected[event] = relevant
    for platform, current in [("codex", selected), ("claude", handlers(ctx.claude_hooks))]:
        require(set(current) == set(EXPECTED[platform]), f"{platform}: hook event list changed")
        for event, expected in EXPECTED[platform].items():
            require(len(current[event]) == 1, f"{platform}: duplicate {event} hook")
            hook = current[event][0]
            require(hook.get("type") == "command", f"{platform}: {event} is no longer a command hook")
            actual = (hook.get("async", False), hook.get("timeout"))
            require(actual == expected, f"{platform} {event}: expected async/timeout {expected}, got {actual}")
            path = script_in(hook)
            if platform == "claude":
                require(path.startswith("${CLAUDE_PLUGIN_ROOT}/"), "Claude hook path routing changed")
                path = str(ctx.claude / path.removeprefix("${CLAUDE_PLUGIN_ROOT}/"))
            require(Path(path).is_file(), f"Missing registered hook: {path}")
    require(summary_timeouts(ctx.codex / "hooks/stop.sh") == [30], "Codex summary timeout changed")
    require(summary_timeouts(ctx.claude / "hooks/stop.sh") == [ctx.expected_claude_timeout],
            "Claude script-level summary timeout changed")
    return f"Claude async/script timeout {ctx.expected_claude_timeout}s; Codex synchronous SessionEnd 3s"


def check_syntax(ctx):
    count = 0
    for root in [ctx.codex, ctx.claude]:
        for folder in [root / "hooks", root / "scripts"]:
            for path in folder.glob("*.sh"):
                command(["bash", "-n", path]);count += 1
            for path in folder.glob("*.py"):
                ast.parse(path.read_text(), filename=str(path));count += 1
    ast.parse(ctx.exit_hook.read_text(), filename=str(ctx.exit_hook))
    return f"{count + 1} shell/Python files parsed"


def check_codex_capture(ctx, provider_test=False):
    with tempfile.TemporaryDirectory(prefix="verify-memsearch-codex-") as directory:
        fixture = Fixture(directory, ctx)
        question = "记录中文 isolated-marker，不调用模型。"
        answer = "中文记录🙂保持完整。" * 150
        if provider_test:
            fixture.config["plugins.codex.summarize.provider"] = "synthetic-api-provider"
            fixture.sync_config()
            journal = fixture.memory / "memory/test.md"
            payload = fixture.root / "work.json"
            payload.write_text(json.dumps({"now": "12:00", "memory_file": str(journal),
                "session_id": "isolated-worker", "transcript_path": "synthetic.jsonl",
                "content": "isolated-marker", "user_question": question, "last_msg": answer}))
            command(["bash", ctx.codex / "hooks/stop.sh", "--worker", payload],
                    env=fixture.env, cwd=fixture.project)
            require(not payload.exists(), "Worker did not consume its payload")
        else:
            rollout = fixture.root / "rollout.jsonl"
            rows = [{"type":"event_msg","payload":{"type":"task_started"}},
                    {"type":"event_msg","payload":{"type":"user_message","message":question}},
                    {"type":"event_msg","payload":{"type":"agent_message","message":answer}}]
            rollout.write_text("\n".join(json.dumps(row) for row in rows) + "\n")
            result = command(["bash", ctx.codex / "hooks/stop.sh"], env=fixture.env, cwd=fixture.project,
                data=json.dumps({"hook_event_name":"Stop", "cwd":str(fixture.project),
                    "session_id":"isolated-public-hook", "transcript_path":str(rollout),
                    "last_assistant_message":answer}))
            require(json.loads(result) == {}, "Unexpected public hook response")
            deadline = time.monotonic() + 8
            while not fixture.done.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
        require(fixture.done.exists(), "Capture/maintenance worker did not finish")
        text = fixture.journal()
        require(f"- User asked: {question}" in text, "User question was not saved")
        require(f"- Codex: {answer[:800]}...\n" in text, "Reply is not preserved at 800 Unicode characters")
        require(not [call for call in fixture.recorded_calls() if call["kind"] in {"model", "forbidden"}],
                "Raw capture attempted a model, API, or indexing command")
        require(not list(fixture.root.glob("memsearch-stop.*")), "Temporary payload was not cleaned up")
    return "Chinese capture passed; zero model calls; maintenance boundary retained"


def check_claude_capture(ctx):
    with tempfile.TemporaryDirectory(prefix="verify-memsearch-claude-") as directory:
        fixture = Fixture(directory, ctx)
        fixture.env["CLAUDE_PLUGIN_ROOT"] = str(ctx.claude)
        transcript = fixture.root / "isolated-claude.jsonl"
        rows = [{"type":"system","message":{"content":"Synthetic check"}},
                {"type":"user","uuid":"test-turn","message":{"content":"记住 isolated-marker。"}},
                {"type":"assistant","message":{"content":[{"type":"text","text":"已记录。"}]}}]
        transcript.write_text("\n".join(json.dumps(row) for row in rows) + "\n")
        output = command(["bash", ctx.claude / "hooks/stop.sh"], env=fixture.env, cwd=fixture.project,
                         data=json.dumps({"transcript_path":str(transcript), "stop_hook_active":False}))
        require(json.loads(output) == {}, "Unexpected Claude hook response")
        text = fixture.journal()
        require("- Claude Code saved the isolated-marker summary." in text, "Simulated summary was not saved")
        require("turn:test-turn" in text, "Transcript anchor was lost")
        calls = fixture.recorded_calls()
        models = [call for call in calls if call["kind"] == "model"]
        require(len(models) == 1 and models[0]["command"] == "claude", "Unexpected model route")
        args = models[0]["args"]
        require("--model" in args and args[args.index("--model")+1] == "haiku", "Claude is not routed to Haiku")
        require(any(call["command"] == "timeout" and call["args"][0] == str(ctx.expected_claude_timeout)
                    for call in calls), "Actual summary invocation did not use the expected timeout")
        require(not [call for call in calls if call["kind"] == "forbidden"], "Hook attempted an unexpected CLI operation")
    return "Haiku route, timeout and journal write passed (model response was simulated)"


def check_process_scope(ctx):
    for root in [ctx.codex, ctx.claude]:
        with tempfile.TemporaryDirectory(prefix="verify-memsearch-scope-") as directory:
            fixture = Fixture(directory, ctx)
            process = subprocess.Popen([sys.executable, "-c", "import time; print('ready',flush=True); time.sleep(30)"],
                                       stdout=subprocess.PIPE, text=True)
            try:
                require(process.stdout.readline().strip() == "ready", "Test process did not start")
                env = {**fixture.env, "MEMSEARCH_NO_WATCH":"", "VERIFY_BACKEND_PID":str(process.pid)}
                command(["bash", "-c", 'source "$1"; kill_orphaned_index', "verification", root/"hooks/common.sh"],
                        env=env, cwd=fixture.project, data="{}")
                time.sleep(0.05)
                require(process.poll() is None, "Cleanup terminated an unrelated simulated Milvus process")
            finally:
                if process.poll() is None:
                    process.terminate()
                process.wait(timeout=5)
                process.stdout.close()
    return "Both cleanup routines preserved unrelated simulated backend processes"


def check_exit(ctx):
    tests = BASE / "local-hooks/test_session_end.py"
    require(tests.is_file(), "Local exit-hook regression checks are missing")
    with tempfile.TemporaryDirectory(prefix="verify-memsearch-exit-") as directory:
        target = Path(directory)
        shutil.copy2(tests, target / "test_session_end.py")
        shutil.copy2(ctx.exit_hook, target / "session-end.py")
        output = command([sys.executable, target / "test_session_end.py"],
                         env={**os.environ, "PYTHONDONTWRITEBYTECODE":"1"})
        result = json.loads(output)
        require(result.get("result") == "passed" and result.get("checks") == 9, "Exit-hook regression checks failed")
    return f"9 checks passed; longest test exit {result['max_exit_seconds']}s"


def check_antigravity_capture(ctx):
    agy_hooks_py = BASE / "antigravity-plugin/hooks.py"
    require(agy_hooks_py.is_file(), "Antigravity hook adapter is missing")
    ast.parse(agy_hooks_py.read_text(), filename=str(agy_hooks_py))
    command([sys.executable, str(BASE / "local-hooks/test_agy_hooks.py")],
            env={**os.environ, "PYTHONDONTWRITEBYTECODE":"1"})
    with tempfile.TemporaryDirectory(prefix="verify-memsearch-agy-") as directory:
        fixture = Fixture(directory, ctx)
        prompt = "<USER_REQUEST>\n验证 Antigravity 记忆钩子与三端互通\n</USER_REQUEST>"
        pre1 = json.loads(command([sys.executable, agy_hooks_py, "PreInvocation"],
            env=fixture.env, cwd=fixture.project,
            data=json.dumps({"invocationNum":1, "conversationId":"agy-conv-1",
                             "workspacePaths":[str(fixture.project)], "lastUserInput":prompt})))
        require("injectSteps" in pre1, "PreInvocation did not inject recall hint on turn start")
        pre2 = json.loads(command([sys.executable, agy_hooks_py, "PreInvocation"],
            env=fixture.env, cwd=fixture.project,
            data=json.dumps({"invocationNum":1, "conversationId":"agy-conv-1",
                             "workspacePaths":[str(fixture.project)], "lastUserInput":prompt})))
        require(pre2 == {}, "PreInvocation did not deduplicate repeated calls within the same turn")
        transcript = fixture.root / "transcript.jsonl"
        rows = [{"step_index":0, "type":"USER_INPUT", "content":prompt},
                {"step_index":1, "type":"PLANNER_RESPONSE", "content":"三端记忆已互通。"}]
        transcript.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n")
        stop_out = json.loads(command([sys.executable, agy_hooks_py, "Stop"],
            env=fixture.env, cwd=fixture.project,
            data=json.dumps({"conversationId":"agy-conv-1", "workspacePaths":[str(fixture.project)],
                             "transcriptPath":str(transcript), "terminationReason":"NO_TOOL_CALL"})))
        require(stop_out == {"decision": "allow"}, "Unexpected AGY Stop hook response")
        deadline = time.monotonic() + 8
        while not fixture.done.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        require(fixture.done.exists(), "AGY Stop worker did not finish")
        text = fixture.journal()
        require("- User asked: 验证 Antigravity 记忆钩子与三端互通" in text, "AGY question was not saved")
        require("- Codex: 三端记忆已互通。" in text, "AGY reply was not saved")
    return "AGY startup deadline regressions, PreInvocation deduplication and Stop capture passed"


def check_three_way_bridge(ctx):
    bridge_tests = BASE / "local-hooks/test_bridge.py"
    require(bridge_tests.is_file(), "3-way bridge regression tests are missing")
    command([sys.executable, str(bridge_tests)],
            env={**os.environ, "PYTHONDONTWRITEBYTECODE":"1"})
    return "3-way rules/skills/MCP/hooks bridge unit tests passed"


def discover(args):
    codex_hooks = load(Path.home() / ".codex/hooks.json")
    stop = [hook for hook in handlers(codex_hooks).get("Stop", []) if "memsearch" in hook.get("command", "")]
    exit_hooks = [hook for hook in handlers(codex_hooks).get("SessionEnd", []) if "memsearch" in hook.get("command", "")]
    require(len(stop) == len(exit_hooks) == 1, "Could not identify unique Codex capture/exit hooks")
    registered_codex = Path(script_in(stop[0])).parent.parent
    registry = load(Path.home() / ".claude/plugins/installed_plugins.json")
    entries = [entry for entry in registry["plugins"]["memsearch@memsearch-plugins"] if entry.get("scope") == "user"]
    require(len(entries) == 1, "Could not identify a unique Claude plugin")
    codex = Path(args.codex_root).expanduser().resolve() if args.codex_root else registered_codex
    claude = Path(args.claude_root).expanduser().resolve() if args.claude_root else Path(entries[0]["installPath"])
    cli = shutil.which("memsearch")
    require(bool(cli), "memsearch is not on PATH")
    config = {key: command([cli, "config", "get", key]).strip() for key in CONFIG_KEYS}
    versions = {"shared_cli":command([cli,"--version"]).strip(),
                "claude_plugin":load(claude/".claude-plugin/plugin.json")["version"],
                "codex_root":str(codex), "claude_root":str(claude)}
    return Context(codex, claude, codex_hooks, load(claude/"hooks/hooks.json"),
                   Path(script_in(exit_hooks[0])), cli, config, versions, args.expected_claude_timeout)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--json", action="store_true", help="Print a machine-readable report")
    parser.add_argument("--codex-root", help="Validate a candidate Codex plugin directory")
    parser.add_argument("--claude-root", help="Validate a candidate Claude plugin directory")
    parser.add_argument("--expected-claude-timeout", type=int, default=110,
                        help="Expected script-level summary timeout in seconds (default: current 110)")
    args = parser.parse_args()
    results = []
    try:
        ctx = discover(args)
    except (AssertionError, OSError, KeyError, ValueError, subprocess.SubprocessError) as error:
        report = {"ok":False, "setup_error":str(error), "checks":[]}
        print(json.dumps(report, ensure_ascii=False, indent=2) if args.json else f"[ERROR] {error}")
        return 2
    tests = [("configuration", check_configuration), ("separate_timeouts", check_hooks),
             ("script_syntax", check_syntax), ("codex_raw_capture", check_codex_capture),
             ("codex_api_route_disabled", lambda ctx: check_codex_capture(ctx, True)),
             ("claude_summary_route", check_claude_capture), ("cleanup_process_scope", check_process_scope),
             ("codex_session_end", check_exit), ("antigravity_capture", check_antigravity_capture),
             ("three_way_bridge", check_three_way_bridge)]
    for name, test in tests:
        try:
            details = test(ctx)
            result = {"name":name, "ok":True, "details":details}
        except (AssertionError, OSError, KeyError, ValueError, SyntaxError, subprocess.SubprocessError) as error:
            result = {"name":name, "ok":False, "details":str(error)}
        results.append(result)
        if not args.json:
            print(f"[{'PASS' if result['ok'] else 'FAIL'}] {name}: {result['details']}", flush=True)
    ok = all(result["ok"] for result in results)
    if args.json:
        print(json.dumps({"ok":ok, "versions":ctx.versions, "checks":results,
                          "scope":"Models simulated; live database and provider availability not tested"},
                         ensure_ascii=False, indent=2))
    else:
        print(f"\n{sum(result['ok'] for result in results)}/{len(results)} groups passed. "
              "No live model/API or database test was performed.")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
