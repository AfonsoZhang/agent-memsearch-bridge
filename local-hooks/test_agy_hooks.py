#!/usr/bin/env python3
"""Offline regressions for the AGY SessionStart deadline."""
from __future__ import annotations

from contextlib import ExitStack
import importlib.util
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch


ADAPTER = Path(__file__).resolve().parent.parent / "antigravity-plugin/hooks.py"
spec = importlib.util.spec_from_file_location("agy_hooks", ADAPTER)
agy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agy)


class SessionStartTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="agy-deadline-test-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.start = self.root / "session-start.sh"
        self.cleanup = self.root / "cleanup.sh"
        self.notice = self.root / "notice.py"
        self.notice_marker = self.root / "notice-ran"
        self.start.write_text('printf \'{"systemMessage":"ready",'
                              '"hookSpecificOutput":{"additionalContext":"$memory-recall history"}}\'\n')
        self.cleanup.write_text("exit 0\n")
        self.notice.write_text(
            f"from pathlib import Path\nPath({str(self.notice_marker)!r}).touch()\n"
            "print('{\"systemMessage\":\"notice\"}')\n"
        )
        stack = ExitStack()
        self.addCleanup(stack.close)
        for name, value in {
            "CODEX_HOOKS_DIR": self.root,
            "CLEANUP_SCRIPT": self.cleanup,
            "UPDATE_NOTICE_SCRIPT": self.notice,
        }.items():
            stack.enter_context(patch.object(agy, name, value))
        stack.enter_context(patch.object(agy, "resolve_project_dir", return_value=self.root))
        stack.enter_context(patch.dict(os.environ, {"MEMSEARCH_DISABLE": ""}))

    def test_normal_start_preserves_context_and_notice(self):
        output = agy.handle_session_start({})
        message = output["injectSteps"][0]["systemMessage"]
        self.assertEqual(message["systemMessage"], "the memory-recall skill history")
        self.assertEqual(message["metadata"]["user_markdown"], "ready\n\nnotice")
        self.assertTrue(self.notice_marker.exists())

    def test_hung_start_skips_later_steps_when_budget_expires(self):
        self.start.write_text("exec sleep 40\n")
        cleanup_marker = self.root / "cleanup-ran"
        self.cleanup.write_text(f"touch '{cleanup_marker}'\n")
        started = time.monotonic()
        with patch.object(agy, "SESSION_START_BUDGET_SECONDS", 0.3):
            output = agy.handle_session_start({})
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(output, {})
        self.assertFalse(cleanup_marker.exists())
        self.assertFalse(self.notice_marker.exists())

    def test_hung_cleanup_preserves_already_loaded_context(self):
        self.cleanup.write_text("exec sleep 40\n")
        started = time.monotonic()
        with patch.object(agy, "SESSION_START_BUDGET_SECONDS", 0.3):
            output = agy.handle_session_start({})
        self.assertLess(time.monotonic() - started, 2)
        message = output["injectSteps"][0]["systemMessage"]
        self.assertEqual(message["metadata"]["user_markdown"], "ready")
        self.assertIn("history", message["systemMessage"])
        self.assertFalse(self.notice_marker.exists())

    def test_project_lookup_counts_toward_shared_budget(self):
        # Simulate the full 27-second path without spending 27 real seconds.
        now = [0.0]

        def project_lookup(payload):
            now[0] += 2
            return self.root

        def slow_start(cmd, **kwargs):
            self.assertEqual(kwargs["timeout"], 25)
            now[0] += kwargs["timeout"]
            return {"systemMessage": "ready"}

        with patch.object(agy.time, "monotonic", side_effect=lambda: now[0]), \
                patch.object(agy, "resolve_project_dir", side_effect=project_lookup), \
                patch.object(agy, "run_json_subhook", side_effect=slow_start) as run_hook, \
                patch.object(agy.subprocess, "run") as run_cleanup:
            output = agy.handle_session_start({})
        self.assertEqual(run_hook.call_count, 1)
        run_cleanup.assert_not_called()
        self.assertEqual(output["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"], "ready")

    def test_hung_notice_uses_only_remaining_budget(self):
        self.notice.write_text("import time\ntime.sleep(40)\n")
        started = time.monotonic()
        with patch.object(agy, "SESSION_START_BUDGET_SECONDS", 0.3):
            output = agy.handle_session_start({})
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(output["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"], "ready")


if __name__ == "__main__":
    unittest.main()
