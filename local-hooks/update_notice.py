#!/usr/bin/env python3
"""Track the user's bridge repository in local session hooks.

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
import subprocess
import sys
import tempfile
import time
import uuid

REPO = "AfonsoZhang/agent-memsearch-bridge"
BRANCH = "main"
PROJECT_ROOT = Path(__file__).resolve().parent.parent
STATE_DIR = Path.home() / ".local/state/agent-memsearch-bridge-notice"
CACHE_SECONDS = 300
WORKER_SECONDS = 120
NAMES = {"bridge": "跨端配置桥接", "codex": "Codex 钩子", "agy": "AGY 钩子",
         "shared": "共享提示词与维护脚本", "local": "本机钩子与更新检查",
         "cleanup": "记忆清理脚本", "project": "项目文件"}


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
    def git(*args):
        process = subprocess.run(["git", "-C", str(PROJECT_ROOT), *args],
                                 capture_output=True, text=True, timeout=2)
        if process.returncode:
            raise RuntimeError("无法识别本机 bridge 项目 Git 版本")
        return process.stdout.strip()

    baseline = git("rev-parse", "HEAD")
    if not re.fullmatch(r"[0-9a-f]{40}", baseline):
        raise RuntimeError("无法识别本机 bridge 项目提交")
    return {"repo": REPO, "branch": BRANCH, "baseline": baseline,
            "dirty": bool(git("status", "--porcelain", "--untracked-files=no"))}


def api(endpoint, select=None):
    argv = ["gh", "api", endpoint]
    if select:
        argv += ["--jq", select]
    process = subprocess.run(argv, capture_output=True, text=True, timeout=15)
    if process.returncode:
        raise RuntimeError("GitHub 查询失败，请检查 gh 登录状态或网络")
    return json.loads(process.stdout)


def evaluate_ci(sha, runs, workflows):
    """Never use checks for another SHA, an older run, or incomplete checks."""
    required = {w["path"]: w["name"] for w in workflows if w.get("state") == "active"}
    if not required:
        return {"state": "no_ci", "details": ["项目未配置启用的 CI 工作流"],
                "url": f"https://github.com/{REPO}/commits/{BRANCH}", "run_ids": []}
    latest = {}
    for run in runs:
        path = run.get("path", "").split("@", 1)[0]
        if run.get("head_sha") == sha and path in required:
            if path not in latest or run["id"] > latest[path]["id"]:
                latest[path] = run
    bad = [path for path, run in latest.items()
           if run.get("status") == "completed" and run.get("conclusion") != "success"]
    pending = [path for path in required if path not in latest]
    pending += [path for path, run in latest.items() if run.get("status") != "completed"]
    state = "failed" if bad else "pending" if pending else "passed"
    affected = bad or pending
    details = [f"{required[path]}: {latest[path].get('conclusion') or 'running'}"
               if path in latest else f"{required[path]}: 未启动" for path in affected]
    url = next((latest[path]["html_url"] for path in affected if path in latest),
               f"https://github.com/{REPO}/actions")
    return {"state": state, "details": details, "url": url,
            "run_ids": [[run["id"], run.get("run_attempt", 1)] for _, run in sorted(latest.items())]}


def affects(component, path):
    prefixes = {"bridge": ("bridge.py",), "codex": ("codex-plugin/",),
                "agy": ("antigravity-plugin/",), "shared": ("_shared/",),
                "local": ("local-hooks/",), "cleanup": ("cleanup/",)}
    return path.startswith(prefixes[component])


def fetch_report(local):
    baseline = local.get("baseline", "")
    if local.get("repo") != REPO or not re.fullmatch(r"[0-9a-f]{40}", baseline):
        raise RuntimeError("无法识别本机 bridge 项目来源版本")
    endpoint = f"repos/{REPO}/git/ref/heads/{BRANCH}"
    sha = api(endpoint)["object"]["sha"]
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise RuntimeError("无法识别项目远端提交")
    report = {"sha": sha, "repo": REPO, "state": "current", "components": [],
              "details": [], "url": f"https://github.com/{REPO}/commits/{BRANCH}",
              "dirty": local.get("dirty", False)}
    if baseline == sha:
        return report
    comparison = api(f"repos/{REPO}/compare/{baseline}...{sha}")
    if comparison.get("status") == "behind":
        return report  # The local checkout already contains the remote commit.
    if comparison.get("behind_by", 0) or len(comparison.get("files", [])) >= 300:
        raise RuntimeError("本机项目与远端存在分叉或差异过多，需要人工核查")
    paths = [path for entry in comparison.get("files", [])
             for path in [entry["filename"], entry.get("previous_filename")] if path]
    report["components"] = [name for name in NAMES if name != "project"
                            and any(affects(name, path) for path in paths)] or ["project"]
    workflows = api(f"repos/{REPO}/actions/workflows?per_page=100")
    if workflows.get("total_count", 0) > len(workflows["workflows"]):
        raise RuntimeError("工作流记录未完整读取，需要人工核查")
    page = api(f"repos/{REPO}/actions/runs?branch={BRANCH}&head_sha={sha}&per_page=100")
    if page.get("total_count", 0) > len(page["workflow_runs"]):
        raise RuntimeError("CI 记录未完整读取，需要人工核查")
    report.update(evaluate_ci(sha, page["workflow_runs"], workflows["workflows"]))
    report["ci_state"] = report["state"]
    if report["state"] == "passed":
        report["state"] = "ready"
    if api(endpoint)["object"]["sha"] != sha:
        raise RuntimeError("项目在检查期间有新提交，下次会话重新核对")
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
        message = f"项目 {sha} 的 CI 已通过，本机有可更新内容：{names}。更新需保留本机定制，并在更新后验证。"
    elif status == "no_ci":
        names = "、".join(NAMES[name] for name in report["components"])
        message = f"项目 {sha} 有新提交：{names}。项目未配置 CI，更新前需本地验证。"
    else:
        labels = {"failed": f"项目 {sha} 的 CI 未通过，需要本地排查，暂不更新",
                  "pending": f"项目 {sha} 的 CI 尚未完成，暂不提示可更新",
                  "unknown": "暂时无法确认云端 CI 结果，暂不提示可更新"}
        message = labels[status] + "。" + "；".join(report.get("details", []))
    stamp = time.strftime("%m-%d %H:%M", time.localtime(report["checked_at"]))
    if report.get("dirty"):
        message += "本机有未提交修改，更新时需保留。"
    return (f"[agent-memsearch-bridge] {message}\n结果时间：{stamp}；详情：{report['url']}\n"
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
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError):
        output = {}
    print(json.dumps(output, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
