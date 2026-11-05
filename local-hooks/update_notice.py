#!/usr/bin/env python3
"""Read fork CI in the background and show results in local session hooks.

SessionStart requests a refresh; UserPromptSubmit only delivers cached results.
No model calls, local verification, installation, or scheduled local polling.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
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
from urllib.parse import quote
import uuid

REPO = "AfonsoZhang/memsearch"
UPSTREAM = "zilliztech/memsearch"
STATE_DIR = Path.home() / ".local/state/memsearch-ci-notice"
CACHE_SECONDS = 300
WORKER_SECONDS = 120
REQUIRED = {"test.yml": "Test", "lint.yml": "Lint"}
OPTIONAL = {"codex-macos.yml": "Codex macOS", "dsh-windows.yml": "DSH Windows"}
NAMES = {"cli": "MemSearch CLI", "codex": "Codex 钩子", "claude": "Claude 插件", "agy": "AGY 钩子"}


def read_json(path, default=None):
    return json.loads(path.read_text()) if path.exists() else default


def signature(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def save_state(state):
    fd, name = tempfile.mkstemp(prefix=".ci-", dir=STATE_DIR)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(state, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        os.replace(name, STATE_DIR / "state.json")
    finally:
        if os.path.exists(name):
            os.unlink(name)


@contextmanager
def locked(blocking=False):
    STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(STATE_DIR / "notice.lock", "a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        yield


def installation():
    result = {}
    binary = shutil.which("memsearch") or str(Path.home() / ".local/bin/memsearch")
    candidates = list(Path(binary).resolve().parent.parent.glob("lib/python*/site-packages/memsearch-*.dist-info"))
    if len(candidates) == 1:
        info = candidates[0]
        version = info.name.removeprefix("memsearch-").removesuffix(".dist-info")
        direct = read_json(info / "direct_url.json", {})
        baseline = direct.get("vcs_info", {}).get("commit_id")
        if not baseline and re.fullmatch(r"\d+\.\d+\.\d+", version):
            baseline = "v" + version
        result["cli"] = {"version": version, "baseline": baseline}
    local = read_json(Path.home() / ".local/share/memsearch/codex-plugin/local-maintenance.json", {})
    if local:
        result["codex"] = {"baseline": local.get("upstream_commit") or local.get("upstream_tag"),
                           "updated_at": local.get("updated_at")}
    registry = read_json(Path.home() / ".claude/plugins/installed_plugins.json", {})
    users = [entry for entry in registry.get("plugins", {}).get("memsearch@memsearch-plugins", [])
             if entry.get("scope") == "user"]
    if len(users) == 1:
        result["claude"] = {"version": users[0].get("version"), "baseline": users[0].get("gitCommitSha")}
    return result


def api(endpoint, select=None):
    argv = ["gh", "api", endpoint]
    if select:
        argv += ["--jq", select]
    process = subprocess.run(argv, capture_output=True, text=True, timeout=15)
    if process.returncode:
        raise RuntimeError("GitHub 查询失败，请检查 gh 登录状态或网络")
    return json.loads(process.stdout)


def evaluate_ci(sha, runs, sync=None):
    """Never use checks for another SHA, an older run, or incomplete checks."""
    if sync and (sync.get("status") != "completed" or sync.get("conclusion") != "success"):
        state = "sync_pending" if sync.get("status") != "completed" else "sync_failed"
        return {"state": state, "details": ["Sync upstream: " + str(sync.get("conclusion") or "running")],
                "url": sync["html_url"], "run_ids": [[sync["id"], sync.get("run_attempt", 1)]]}
    latest = {}
    for run in runs:
        path = run.get("path", "").split("@", 1)[0].rsplit("/", 1)[-1]
        if run.get("head_sha") == sha and path in REQUIRED | OPTIONAL:
            if path not in latest or run["id"] > latest[path]["id"]:
                latest[path] = run
    bad = [path for path, run in latest.items()
           if run.get("status") == "completed" and run.get("conclusion") != "success"]
    pending = [path for path in REQUIRED if path not in latest]
    pending += [path for path, run in latest.items() if run.get("status") != "completed"]
    state = "failed" if bad else "pending" if pending else "passed"
    affected = bad or pending
    details = [f"{(REQUIRED | OPTIONAL)[path]}: {latest[path].get('conclusion') or 'running'}"
               if path in latest else f"{REQUIRED[path]}: 未启动" for path in affected]
    url = next((latest[path]["html_url"] for path in affected if path in latest),
               f"https://github.com/{REPO}/actions")
    return {"state": state, "details": details, "url": url,
            "run_ids": [[run["id"], run.get("run_attempt", 1)] for _, run in sorted(latest.items())]}


def affects(component, path):
    if component == "cli":
        return path.startswith("src/") or path in {"pyproject.toml", "uv.lock"}
    prefixes = {"codex": ("plugins/codex/", "plugins/_shared/"),
                "claude": ("plugins/claude-code/", "plugins/_shared/", ".claude-plugin/")}
    return path.startswith(prefixes[component])


def fetch_report(local):
    sha = api(f"repos/{REPO}/git/ref/heads/main")["object"]["sha"]
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise RuntimeError("无法识别 fork 提交")
    page = api(f"repos/{REPO}/actions/runs?branch=main&head_sha={sha}&per_page=100")
    if page.get("total_count", 0) > len(page["workflow_runs"]):
        raise RuntimeError("CI 记录未完整读取，需要人工核查")
    syncs = api(f"repos/{REPO}/actions/workflows/sync-upstream.yml/runs?branch=main&per_page=1")["workflow_runs"]
    report = {"sha": sha, **evaluate_ci(sha, page["workflow_runs"], syncs[0] if syncs else None)}
    report["ci_state"] = report["state"]
    if report["state"] in {"passed", "pending"}:
        resolved, comparisons, changed = {}, {}, []
        if not local:
            raise RuntimeError("无法识别本机 MemSearch 安装")
        for component, info in local.items():
            baseline = info.get("baseline")
            if not isinstance(baseline, str) or not re.fullmatch(r"[A-Za-z0-9._/-]+", baseline):
                raise RuntimeError(f"无法识别本机 {NAMES[component]} 的来源版本")
            if baseline not in resolved:
                resolved[baseline] = baseline if re.fullmatch(r"[0-9a-f]{40}", baseline) else api(
                    f"repos/{UPSTREAM}/commits/{quote(baseline, safe='')}", "{sha:.sha}")["sha"]
            base_sha = resolved[baseline]
            if base_sha not in comparisons:
                comparison = api(f"repos/{REPO}/compare/{base_sha}...{sha}")
                if comparison.get("behind_by", 0) or len(comparison.get("files", [])) >= 300:
                    raise RuntimeError("本机来源与 fork 存在分叉或差异过多，需要人工核查")
                comparisons[base_sha] = [path for entry in comparison.get("files", [])
                                         for path in [entry["filename"], entry.get("previous_filename")]
                                         if path]
            if any(affects(component, path) for path in comparisons[base_sha]):
                changed.append(component)
        if report["state"] == "passed":
            report["state"] = "ready" if changed else "current"
        elif not changed:
            # Sync/schedule-only commits intentionally need no new CI run.
            report["state"] = "current"
        report["components"] = changed
    if api(f"repos/{REPO}/git/ref/heads/main")["object"]["sha"] != sha:
        raise RuntimeError("fork 在检查期间有新提交，下次会话重新核对")
    return report


def worker(request_id):
    with locked(True):
        state = read_json(STATE_DIR / "state.json", {})
        request = state.get("refresh", {})
        if request.get("id") != request_id:
            return
    try:
        report = fetch_report(request["installation"])
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as error:
        report = {"state": "unknown", "details": [str(error)[:180]], "url": f"https://github.com/{REPO}/actions"}
    report.update(checked_at=time.time(), installation_key=request["installation_key"])
    with locked(True):
        state = read_json(STATE_DIR / "state.json", {})
        if state.get("refresh", {}).get("id") == request_id:
            state["report"] = report
            state.pop("refresh", None)
            save_state(state)


def render(report):
    status, sha = report["state"], report.get("sha", "")[:7]
    if status == "current":
        return ""
    if status == "ready":
        names = "、".join(NAMES[name] for name in report["components"])
        message = f"fork {sha} 的 CI 已通过，本机有可更新内容：{names}。更新需保留本机定制，并在更新后验证。"
    else:
        labels = {"failed": f"fork {sha} 的 CI 未通过，需要本地排查，暂不更新",
                  "pending": f"fork {sha} 的 CI 尚未完成，暂不提示可更新",
                  "sync_failed": "云端同步未通过，需要处理；此前通过的 CI 不代表新更新可用",
                  "sync_pending": "云端正在同步，等待新提交的 CI 结果",
                  "unknown": "暂时无法确认云端 CI 结果，暂不提示可更新"}
        message = labels[status] + "。" + "；".join(report.get("details", []))
    stamp = time.strftime("%m-%d %H:%M", time.localtime(report["checked_at"]))
    return (f"[MemSearch] {message}\n结果时间：{stamp}；详情：{report['url']}\n"
            "此提示不自动运行本地验证或安装；是否处理由用户决定。")


def notice(platform, hook_event):
    if hook_event not in {"SessionStart", "UserPromptSubmit"}:
        return {}
    local = installation()
    key, now = signature(local), time.time()
    with locked():
        state = read_json(STATE_DIR / "state.json", {})
        report = state.get("report", {})
        refresh = state.get("refresh", {})
        fresh = report.get("installation_key") == key and now - report.get("checked_at", 0) < CACHE_SECONDS
        running = refresh.get("installation_key") == key and now - refresh.get("started_at", 0) < WORKER_SECONDS
        if hook_event == "SessionStart" and not fresh and not running:
            request_id = uuid.uuid4().hex
            state["refresh"] = {"id": request_id, "started_at": now, "installation": local, "installation_key": key}
            save_state(state)
            try:
                subprocess.Popen([sys.executable, str(Path(__file__).resolve()), platform, "--worker", request_id],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 cwd=Path.home(), start_new_session=True, close_fds=True)
            except OSError:
                state.pop("refresh", None)
                save_state(state)
            return {}
        if running:
            return {}
        if refresh:
            report = {"state": "unknown", "details": ["后台查询未完成，下次新会话重试"],
                      "url": f"https://github.com/{REPO}/actions", "checked_at": now, "installation_key": key}
            state.update(report=report)
            state.pop("refresh", None)
            save_state(state)
        if report.get("installation_key") != key or now - report.get("checked_at", 0) > 1800:
            return {}
        message = render(report)
        token = signature({k: v for k, v in report.items() if k != "checked_at"})
        delivered = state.setdefault("delivered", {})
        if not message or delivered.get(platform) == token:
            return {}
        delivered[platform] = token
        save_state(state)
    output = {"systemMessage": message}
    if platform == "claude":
        output["hookSpecificOutput"] = {"hookEventName": hook_event, "additionalContext": message}
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("platform", choices=["codex", "claude", "agy"])
    parser.add_argument("--worker")
    args = parser.parse_args()
    if args.worker:
        if not re.fullmatch(r"[0-9a-f]{32}", args.worker):
            return 2
        worker(args.worker)
        return 0
    if any(os.environ.get(key) == "1" for key in ["MEMSEARCH_DISABLE", "MEMSEARCH_NO_WATCH", "MEMSEARCH_IN_STOP_WORKER"]):
        print("{}")
        return 0
    try:
        data = json.load(sys.stdin)
        event = data.get("hook_event_name", "") if isinstance(data, dict) else ""
        output = notice(args.platform, event)
    except (OSError, ValueError, KeyError, TypeError):
        output = {}
    print(json.dumps(output, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
