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
LOCAL = {"cli": {"version": "0.4.23", "baseline": "v0.4.23"},
         "codex": {"baseline": "v0.4.23"}, "claude": {"baseline": BASE}}


def run(path="test.yml", identifier=1, conclusion="success", status="completed", sha=HEAD):
    return {"id": identifier, "path": ".github/workflows/" + path, "head_sha": sha,
            "conclusion": conclusion, "status": status, "run_attempt": 1,
            "html_url": f"https://github.com/{m.REPO}/actions/runs/{identifier}"}


def passed():
    return [run(), run("lint.yml", 2)]


class CIResults(unittest.TestCase):
    def test_old_sha_cannot_make_current_commit_green(self):
        self.assertEqual(m.evaluate_ci(HEAD, [run(sha=BASE), run("lint.yml", 2, sha=BASE)])["state"], "pending")

    def test_new_failed_run_overrides_old_success(self):
        result = m.evaluate_ci(HEAD, passed() + [run(identifier=3, conclusion="failure")])
        self.assertEqual(result["state"], "failed")
        self.assertIn("/3", result["url"])

    def test_incomplete_missing_or_non_success_checks_are_not_green(self):
        self.assertEqual(m.evaluate_ci(HEAD, [run()])["state"], "pending")
        self.assertEqual(m.evaluate_ci(HEAD, [run(status="in_progress", conclusion=None), run("lint.yml", 2)])["state"], "pending")
        for conclusion in ["failure", "cancelled", "timed_out", "action_required", "skipped", "neutral"]:
            with self.subTest(conclusion=conclusion):
                self.assertEqual(m.evaluate_ci(HEAD, [run(conclusion=conclusion), run("lint.yml", 2)])["state"], "failed")

    def test_platform_ci_blocks_but_document_deployment_is_separate(self):
        self.assertEqual(m.evaluate_ci(HEAD, passed() + [run("codex-macos.yml", 3, "failure")])["state"], "failed")
        self.assertEqual(m.evaluate_ci(HEAD, passed() + [run("docs.yml", 3, "failure")])["state"], "passed")

    def test_failed_sync_blocks_old_success(self):
        self.assertEqual(m.evaluate_ci(HEAD, passed(), run("sync-upstream.yml", 5, "failure"))["state"], "sync_failed")

    def fetch(self, paths, moved=False, ci_runs=None):
        heads = iter([HEAD, "c" * 40 if moved else HEAD])
        comparisons = []
        ci_runs = passed() if ci_runs is None else ci_runs

        def fake(endpoint, select=None):
            if endpoint.endswith("git/ref/heads/main"):
                return {"object": {"sha": next(heads)}}
            if "actions/runs?" in endpoint:
                self.assertIn("head_sha=" + HEAD, endpoint)
                return {"total_count": len(ci_runs), "workflow_runs": ci_runs}
            if "sync-upstream.yml/runs?" in endpoint:
                return {"workflow_runs": [run("sync-upstream.yml", 5)]}
            if "/commits/" in endpoint:
                return {"sha": BASE}
            if "/compare/" in endpoint:
                comparisons.append(endpoint)
                return {"behind_by": 0, "files": [p if isinstance(p, dict) else {"filename": p} for p in paths]}
            raise AssertionError(endpoint)

        with patch.object(m, "api", side_effect=fake):
            report = m.fetch_report(LOCAL)
        self.assertEqual(len(comparisons), 1, "Identical installed baselines should share one comparison")
        return report

    def test_ci_or_document_only_changes_do_not_request_installation(self):
        report = self.fetch([".github/workflows/sync-upstream.yml", "README.md"])
        self.assertEqual(report["state"], "current")

    def test_schedule_only_commit_does_not_wait_for_intentionally_absent_ci(self):
        report = self.fetch([".github/workflows/sync-upstream.yml"], ci_runs=[])
        self.assertEqual(report["state"], "current")
        self.assertEqual(report["ci_state"], "pending")

    def test_runtime_change_still_requires_new_ci(self):
        report = self.fetch(["src/memsearch/cli.py"], ci_runs=[])
        self.assertEqual(report["state"], "pending")

    def test_passed_ci_and_real_runtime_changes_request_the_right_components(self):
        report = self.fetch(["src/memsearch/cli.py", "plugins/_shared/scripts/maintenance-runner.py"])
        self.assertEqual(report["state"], "ready")
        self.assertEqual(set(report["components"]), {"cli", "codex", "claude"})

    def test_branch_change_during_query_rejects_snapshot(self):
        with self.assertRaisesRegex(RuntimeError, "新提交"):
            self.fetch(["src/memsearch/cli.py"], moved=True)

    def test_renaming_runtime_code_out_of_its_directory_still_counts(self):
        report = self.fetch([{"filename": "archive/cli.py", "previous_filename": "src/memsearch/cli.py"}])
        self.assertEqual(report["components"], ["cli"])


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
