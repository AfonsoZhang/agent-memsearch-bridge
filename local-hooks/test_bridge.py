#!/usr/bin/env python3
"""Offline unit tests for the 3-way Claude Code / Codex / Antigravity bridge."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

BRIDGE_PATH = Path(__file__).resolve().parent.parent / "bridge.py"
spec = importlib.util.spec_from_file_location("bridge", BRIDGE_PATH)
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="memsearch-bridge-test-")
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)

    def test_toml_mcp_parser_handles_multiline_arrays_and_disabled_flags(self):
        sample = '''
[mcp_servers.alpha]
command = "/usr/bin/python3"
args = [
    "-m",
    "alpha.server",
]

[mcp_servers.beta]
enabled = false
command = "node"
args = ["index.js"]
'''
        parsed = bridge.parse_toml_mcp_servers(sample)
        self.assertEqual(parsed["alpha"]["command"], "/usr/bin/python3")
        self.assertEqual(parsed["alpha"]["args"], ["-m", "alpha.server"])
        self.assertFalse(parsed["beta"]["enabled"])

    def test_redact_mapping_masks_secrets_but_keeps_env_refs(self):
        raw = {
            "apiKey": "sk-secret-value",
            "api_key_ref": "env:OPENAI_API_KEY",
            "nested": {"authToken": "ghp_12345", "command": "python3"},
        }
        redacted = bridge.redact_mapping(raw)
        self.assertEqual(redacted["apiKey"], "<REDACTED>")
        self.assertEqual(redacted["api_key_ref"], "env:OPENAI_API_KEY")
        self.assertEqual(redacted["nested"]["authToken"], "<REDACTED>")
        self.assertEqual(redacted["nested"]["command"], "python3")

    def test_sync_skills_mcp_hooks_and_rules_across_three_platforms(self):
        # 1. Create synthetic rules with drift
        (self.home / "AGENTS.md").write_text(
            "1. **规则一**：内容 `~/.Codex/skills/`\n2. **规则二**：(`.codex/skills/foo/SKILL.md`)\n",
            encoding="utf-8",
        )
        (self.home / "CLAUDE.md").write_text(
            "1. **规则一**：内容 `~/.claude/skills/`\n",
            encoding="utf-8",
        )

        # 2. Create skills in each platform
        for path in [
            self.home / ".claude/skills/skill-a",
            self.home / ".codex/skills/skill-b",
            self.home / ".agents/skills/memory-recall",
        ]:
            path.mkdir(parents=True)
            (path / "SKILL.md").write_text("---\nname: test\n---\n", encoding="utf-8")

        (self.home / ".claude").mkdir(exist_ok=True)
        (self.home / ".claude/settings.json").write_text(
            json.dumps({
                "enabledPlugins": {"memsearch@memsearch-plugins": True},
                "hooks": {"SessionStart": []},
            }),
            encoding="utf-8",
        )

        # 3. Create Codex MCP config
        (self.home / ".codex").mkdir(exist_ok=True)
        (self.home / ".codex/config.toml").write_text(
            '[mcp_servers.demo]\ncommand = "python3"\nargs = ["-m", "demo"]\n',
            encoding="utf-8",
        )

        # Run sync --apply
        actions_rules = bridge.sync_rules(self.home, apply=True)
        actions_skills = bridge.sync_skills(self.home, apply=True)
        actions_mcp = bridge.sync_mcp(self.home, apply=True)
        actions_hooks = bridge.sync_hooks(self.home, BRIDGE_PATH.parent, apply=True)

        self.assertTrue(actions_rules)
        self.assertTrue(actions_skills)
        self.assertTrue(actions_mcp)
        self.assertTrue(actions_hooks)

        # Verify all 3 platforms are now in sync
        report = bridge.build_status_report(self.home, BRIDGE_PATH.parent)
        self.assertTrue(report["rules"]["in_sync"])
        self.assertEqual(report["skills"]["missing"]["claude"], [])
        self.assertEqual(report["skills"]["missing"]["codex"], [])
        self.assertEqual(report["skills"]["missing"]["agy"], [])
        self.assertTrue(report["mcp"]["servers"]["demo"]["agy"])
        self.assertTrue(report["hooks"]["platforms"]["agy"]["configured"])

        # Re-running sync should be a no-op
        self.assertEqual(bridge.sync_rules(self.home, apply=False), [])
        self.assertEqual(bridge.sync_skills(self.home, apply=False), [])
        self.assertEqual(bridge.sync_mcp(self.home, apply=False), [])
        self.assertEqual(bridge.sync_hooks(self.home, BRIDGE_PATH.parent, apply=False), [])


if __name__ == "__main__":
    unittest.main()
