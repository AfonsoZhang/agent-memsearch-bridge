#!/usr/bin/env python3
"""Offline regression checks for CI-to-local notices; no models or live DB."""
import importlib.util
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("ci_notice", Path(__file__).with_name("update_notice.py"))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
HEAD, BASE = "a" * 40, "b" * 40
LOCAL = {"repo": m.REPO, "branch": "main", "baseline": BASE, "dirty": False}
WORKFLOWS = [{"path": ".github/workflows/ci.yml", "name": "CI", "state": "active"}]


def run(path="ci.yml", identifier=1, conclusion="success", status="completed", sha=HEAD):
    return {"id": identifier, "path": ".github/workflows/" + path, "head_sha": sha,
            "conclusion": conclusion, "status": status, "run_attempt": 1,
            "html_url": f"https://github.com/{m.REPO}/actions/runs/{identifier}"}


class CIResults(unittest.TestCase):
    def test_old_sha_cannot_make_current_commit_green(self):
        self.assertEqual(m.evaluate_ci(HEAD, [run(sha=BASE)], WORKFLOWS)["state"], "pending")

    def test_new_failed_run_overrides_old_success(self):
        result = m.evaluate_ci(HEAD, [run(), run(identifier=3, conclusion="failure")], WORKFLOWS)
        self.assertEqual(result["state"], "failed")
        self.assertIn("/3", result["url"])

    def test_missing_incomplete_and_unsuccessful_runs_are_not_green(self):
        self.assertEqual(m.evaluate_ci(HEAD, [], WORKFLOWS)["state"], "pending")
        self.assertEqual(m.evaluate_ci(HEAD, [run(status="in_progress", conclusion=None)], WORKFLOWS)["state"], "pending")
        for conclusion in ["failure", "cancelled", "timed_out", "action_required", "skipped", "neutral"]:
            with self.subTest(conclusion=conclusion):
                self.assertEqual(m.evaluate_ci(HEAD, [run(conclusion=conclusion)], WORKFLOWS)["state"], "failed")

    def test_no_workflows_is_not_ci_success(self):
        self.assertEqual(m.evaluate_ci(HEAD, [], [])["state"], "no_ci")
        disabled = [{**WORKFLOWS[0], "state": "disabled_manually"}]
        self.assertEqual(m.evaluate_ci(HEAD, [run()], disabled)["state"], "no_ci")

    def fetch(self, paths, moved=False, ci_runs=None, workflows=WORKFLOWS, comparison_status="ahead"):
        heads = iter([HEAD, "c" * 40 if moved else HEAD])
        ci_runs = [run()] if ci_runs is None else ci_runs

        def fake(endpoint, select=None):
            self.assertTrue(endpoint.startswith(f"repos/{m.REPO}/"))
            self.assertNotIn("sync-upstream", endpoint)
            if endpoint.endswith("git/ref/heads/main"):
                return {"object": {"sha": next(heads)}}
            if "actions/workflows?" in endpoint:
                return {"total_count": len(workflows), "workflows": workflows}
            if "actions/runs?" in endpoint:
                self.assertIn("head_sha=" + HEAD, endpoint)
                return {"total_count": len(ci_runs), "workflow_runs": ci_runs}
            if "/compare/" in endpoint:
                self.assertIn(BASE + "..." + HEAD, endpoint)
                return {"status": comparison_status, "behind_by": int(comparison_status in {"diverged", "behind"}),
                        "files": [p if isinstance(p, dict) else {"filename": p} for p in paths]}
            raise AssertionError(endpoint)

        with patch.object(m, "api", side_effect=fake):
            return m.fetch_report(LOCAL)

    def test_installed_head_does_not_report_updates_or_need_ci(self):
        with patch.object(m, "api", return_value={"object": {"sha": BASE}}) as api:
            self.assertEqual(m.fetch_report(LOCAL)["state"], "current")
        self.assertEqual(api.call_count, 1)

    def test_document_changes_are_project_updates(self):
        self.assertEqual(self.fetch(["README.md"])["components"], ["project"])

    def test_runtime_change_requires_current_ci_when_configured(self):
        self.assertEqual(self.fetch(["bridge.py"], ci_runs=[])["state"], "pending")

    def test_no_ci_still_notifies_new_project_commits_without_claiming_success(self):
        report = self.fetch(["bridge.py"], ci_runs=[], workflows=[])
        self.assertEqual(report["state"], "no_ci")
        message = m.render({**report, "checked_at": time.time()})
        self.assertIn("未配置 CI", message)
        self.assertNotIn("CI 已通过", message)

    def test_passed_ci_and_changes_identify_bridge_components(self):
        report = self.fetch(["bridge.py", "antigravity-plugin/hooks.py", "codex-plugin/hooks/stop.sh",
                             "_shared/prompts/summarize.txt", "local-hooks/update_notice.py", "cleanup/cleanup.sh"])
        self.assertEqual(report["state"], "ready")
        self.assertEqual(set(report["components"]), {"bridge", "agy", "codex", "shared", "local", "cleanup"})

    def test_branch_change_during_query_rejects_snapshot(self):
        with self.assertRaisesRegex(RuntimeError, "新提交"):
            self.fetch(["bridge.py"], moved=True)

    def test_divergence_rejected_and_local_ahead_is_current(self):
        with self.assertRaisesRegex(RuntimeError, "分叉"):
            self.fetch(["bridge.py"], comparison_status="diverged")
        self.assertEqual(self.fetch([], comparison_status="behind")["state"], "current")

    def test_renamed_runtime_file_counts(self):
        report = self.fetch([{"filename": "archive/stop.sh", "previous_filename": "codex-plugin/hooks/stop.sh"}])
        self.assertEqual(report["components"], ["codex"])

    def test_old_memsearch_baselines_are_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "来源版本"):
            m.fetch_report({"cli": {"baseline": "v0.4.23"}})

    def test_dirty_checkout_warning_is_preserved(self):
        report = self.fetch(["bridge.py"])
        self.assertIn("未提交修改", m.render({**report, "dirty": True, "checked_at": time.time()}))


class HookDelivery(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="memsearch-ci-notice-test-")
        self.addCleanup(self.temp.cleanup)
        for target, value in [("STATE_DIR", Path(self.temp.name)), ("installation", lambda: LOCAL)]:
            manager = patch.object(m, target, value)
            manager.start()
            self.addCleanup(manager.stop)
        self.spawn = patch.object(m.subprocess, "Popen").start()
        self.addCleanup(patch.stopall)

    def report(self, state="failed"):
        return {"state": state, "sha": HEAD, "components": ["codex"], "details": ["Test: failure"],
                "url": f"https://github.com/{m.REPO}/actions/runs/1", "run_ids": [[1, 1]],
                "checked_at": time.time(), "installation_key": m.signature(LOCAL)}

    def test_refresh_is_background_and_is_not_duplicated(self):
        self.assertEqual(m.notice("codex", "SessionStart"), {})
        self.assertEqual(m.notice("claude", "SessionStart"), {})
        self.assertEqual(m.notice("codex", "UserPromptSubmit"), {})
        self.assertEqual(self.spawn.call_count, 1)
        self.assertIn("--worker", self.spawn.call_args.args[0])

    def test_deliver_once_per_client_and_again_when_result_changes(self):
        m.save_state({"report": self.report()})
        self.assertIn("CI 未通过", m.notice("codex", "SessionStart")["systemMessage"])
        self.assertEqual(m.notice("codex", "UserPromptSubmit"), {})
        self.assertIn("additionalContext", m.notice("claude", "UserPromptSubmit")["hookSpecificOutput"])
        self.assertEqual(m.notice("claude", "UserPromptSubmit"), {})
        state = m.read_json(m.STATE_DIR / "state.json")
        state["report"] = self.report("ready")
        m.save_state(state)
        self.assertIn("可更新内容", m.notice("codex", "UserPromptSubmit")["systemMessage"])

    def test_current_or_changed_installation_never_shows_old_update(self):
        m.save_state({"report": self.report("current")})
        self.assertEqual(m.notice("codex", "UserPromptSubmit"), {})
        report = self.report("ready")
        report["installation_key"] = "old installation"
        m.save_state({"report": report})
        self.assertEqual(m.notice("codex", "UserPromptSubmit"), {})

    def test_worker_error_reports_unknown_without_installing_or_verifying(self):
        request_id = "e" * 32
        m.save_state({"refresh": {"id": request_id, "installation": LOCAL, "installation_key": m.signature(LOCAL)}})
        with patch.object(m, "fetch_report", side_effect=RuntimeError("network unavailable")):
            m.worker(request_id)
        state = m.read_json(m.STATE_DIR / "state.json")
        self.assertEqual(state["report"]["state"], "unknown")
        self.assertNotIn("refresh", state)
        self.assertIn("暂时无法确认", m.notice("codex", "UserPromptSubmit")["systemMessage"])

    def test_unrelated_hook_does_nothing(self):
        self.assertEqual(m.notice("codex", "Stop"), {})
        self.spawn.assert_not_called()


if __name__ == "__main__":
    unittest.main()
