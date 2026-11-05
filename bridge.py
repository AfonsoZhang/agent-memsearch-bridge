#!/usr/bin/env python3
"""Unified configuration & MemSearch bridge across Claude Code, Codex CLI, and Antigravity (AGY).

Synchronizes and audits the four customization pillars across the three agents:
1. Rules:   CLAUDE.md <-> AGENTS.md (shared routing rules with platform path adaptation)
2. Skills:  ~/.claude/skills <-> ~/.codex/skills <-> ~/.agents/skills + .agents/skills.json
            (respecting Codex's dual ~/.agents + ~/.codex discovery and Claude's plugins)
3. MCP:     ~/.claude.json <-> ~/.codex/config.toml <-> ~/.gemini/config/mcp_config.json
4. Hooks:   ~/.claude/settings.json <-> ~/.codex/hooks.json <-> ~/.agents/hooks.json (MemSearch)

Compatible with Python 3.10+ (stdlib only). Never logs or exports secret values.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import json
import os
import re
import shutil
import subprocess
import sys
import time

EXCLUDED_SKILL_NAMES = {
    ".system",
    "synced",
    "import-to-claude-code",
}

MEMSEARCH_PLUGIN_SKILLS = {
    "memory-config",
    "memory-recall",
    "memory-to-skill",
}

SENSITIVE_KEY_RE = re.compile(r"(key|token|secret|password|credential|auth|cookie)", re.IGNORECASE)
RULE_NUM_RE = re.compile(r"^(\d+[a-z]?)\.\s+\*\*(.+?)\*\*", re.MULTILINE)


def redact_mapping(obj: object) -> object:
    """Recursively redact sensitive keys in dicts/lists for safe display/export."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if SENSITIVE_KEY_RE.search(str(k)) and isinstance(v, str) and v and not v.startswith("env:"):
                out[k] = "<REDACTED>"
            else:
                out[k] = redact_mapping(v)
        return out
    if isinstance(obj, list):
        return [redact_mapping(x) for x in obj]
    return obj


def parse_toml_mcp_servers(toml_text: str) -> dict[str, dict]:
    """Parse [mcp_servers.<name>] sections from Codex config.toml (Python 3.10+ stdlib)."""
    try:
        import tomllib  # type: ignore
        data = tomllib.loads(toml_text)
        raw = data.get("mcp_servers", {})
        return raw if isinstance(raw, dict) else {}
    except ImportError:
        pass
    except Exception:
        pass

    servers: dict[str, dict] = {}
    current_server: str | None = None
    lines = toml_text.splitlines()
    i = 0
    while i < len(lines):
        raw_line = lines[i].strip()
        i += 1
        if not raw_line or raw_line.startswith("#"):
            continue
        if raw_line.startswith("["):
            m = re.match(r'^\[mcp_servers\.([A-Za-z0-9_.-]+|"[^"]+")\]$', raw_line)
            if m:
                current_server = m.group(1).strip('"')
                servers.setdefault(current_server, {})
            else:
                current_server = None
            continue
        if current_server is None or "=" not in raw_line:
            continue
        key, val = raw_line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if val.startswith("[") and not val.endswith("]"):
            buf = [val]
            while i < len(lines):
                nxt = lines[i].strip()
                i += 1
                if not nxt.startswith("#"):
                    buf.append(nxt)
                if nxt.endswith("]"):
                    break
            val = " ".join(buf)
        try:
            if val in ("true", "false"):
                servers[current_server][key] = val == "true"
            elif re.fullmatch(r"-?\d+", val):
                servers[current_server][key] = int(val)
            elif val.startswith("["):
                cleaned = re.sub(r",\s*\]$", "]", val)
                servers[current_server][key] = json.loads(cleaned)
            elif val.startswith('"') and val.endswith('"'):
                servers[current_server][key] = json.loads(val)
        except Exception:
            pass
    return servers


def read_json_safe(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        txt = path.read_text(encoding="utf-8").strip()
        if not txt:
            return {}
        data = json.loads(txt)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def write_json_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def discover_skills(root: Path) -> dict[str, dict]:
    """Return skill_name -> {path, realpath, is_symlink, valid, broken}."""
    results: dict[str, dict] = {}
    if not root.is_dir():
        return results
    for entry in sorted(root.iterdir(), key=lambda p: p.name):
        name = entry.name
        if name in EXCLUDED_SKILL_NAMES or name.startswith("."):
            continue
        is_link = entry.is_symlink()
        if is_link and not entry.exists():
            results[name] = {
                "path": str(entry),
                "realpath": str(os.readlink(entry)),
                "is_symlink": True,
                "valid": False,
                "broken": True,
            }
            continue
        if entry.is_dir() and (entry / "SKILL.md").is_file():
            results[name] = {
                "path": str(entry),
                "realpath": str(entry.resolve()),
                "is_symlink": is_link,
                "valid": True,
                "broken": False,
            }
    return results


def claude_has_memsearch_plugin(home: Path) -> bool:
    settings = read_json_safe(home / ".claude/settings.json")
    enabled = settings.get("enabledPlugins", {})
    return isinstance(enabled, dict) and bool(enabled.get("memsearch@memsearch-plugins"))


def agy_mounted_skill_names(home: Path, by_platform: dict[str, dict[str, dict]]) -> set[str]:
    names = {n for n, info in by_platform["agy"].items() if info["valid"]}
    skills_json = read_json_safe(home / ".agents/skills.json")
    entries = skills_json.get("entries", [])
    if not isinstance(entries, list):
        return names
    for item in entries:
        if not isinstance(item, dict):
            continue
        raw_path = str(item.get("path") or "").strip()
        if not raw_path:
            continue
        if raw_path.startswith("~/"):
            entry_dir = home / raw_path[2:]
        elif raw_path.startswith("/"):
            entry_dir = Path(raw_path)
        else:
            entry_dir = home / raw_path
        excludes = [re.compile(pat) for pat in item.get("exclude", []) if isinstance(pat, str)]
        for skill_name, info in discover_skills(entry_dir).items():
            if not info["valid"]:
                continue
            if any(rx.search(skill_name) for rx in excludes):
                continue
            names.add(skill_name)
    return names


def audit_rules(home: Path) -> dict:
    claude_md = home / "CLAUDE.md"
    agents_md = home / "AGENTS.md"
    gemini_md = home / "GEMINI.md"

    claude_rules = {}
    agents_rules = {}
    if claude_md.is_file():
        for num, title in RULE_NUM_RE.findall(claude_md.read_text(encoding="utf-8")):
            claude_rules[num] = title
    if agents_md.is_file():
        for num, title in RULE_NUM_RE.findall(agents_md.read_text(encoding="utf-8")):
            agents_rules[num] = title

    only_in_agents = sorted(set(agents_rules) - set(claude_rules))
    only_in_claude = sorted(set(claude_rules) - set(agents_rules))

    return {
        "claude_md_exists": claude_md.is_file(),
        "agents_md_exists": agents_md.is_file(),
        "gemini_md_exists": gemini_md.is_file(),
        "claude_rule_ids": sorted(claude_rules.keys()),
        "agents_rule_ids": sorted(agents_rules.keys()),
        "only_in_agents": [{"id": k, "title": agents_rules[k]} for k in only_in_agents],
        "only_in_claude": [{"id": k, "title": claude_rules[k]} for k in only_in_claude],
        "in_sync": not only_in_agents and not only_in_claude,
    }


def audit_skills(home: Path) -> dict:
    roots = {
        "claude": home / ".claude/skills",
        "codex": home / ".codex/skills",
        "agy": home / ".agents/skills",
    }
    by_platform = {p: discover_skills(r) for p, r in roots.items()}
    all_names = sorted({
        name
        for p_map in by_platform.values()
        for name, info in p_map.items()
        if info["valid"]
    })

    has_claude_ms_plugin = claude_has_memsearch_plugin(home)
    agy_effective = agy_mounted_skill_names(home, by_platform)
    codex_effective = {
        n for n, info in by_platform["codex"].items() if info["valid"]
    } | {
        n for n, info in by_platform["agy"].items() if info["valid"]
    }
    claude_effective = {
        n for n, info in by_platform["claude"].items() if info["valid"]
    } | (MEMSEARCH_PLUGIN_SKILLS if has_claude_ms_plugin else set())

    matrix = {}
    missing_by_platform: dict[str, list[str]] = {"claude": [], "codex": [], "agy": []}
    for name in all_names:
        in_claude = name in claude_effective
        in_codex = name in codex_effective
        in_agy = name in agy_effective
        matrix[name] = {
            "claude": in_claude,
            "codex": in_codex,
            "agy": in_agy,
        }
        if not in_claude:
            missing_by_platform["claude"].append(name)
        if not in_codex:
            missing_by_platform["codex"].append(name)
        if not in_agy:
            missing_by_platform["agy"].append(name)

    broken = {
        p: [name for name, info in p_map.items() if info["broken"]]
        for p, p_map in by_platform.items()
    }
    return {
        "total_unique_skills": len(all_names),
        "skills": all_names,
        "missing": missing_by_platform,
        "broken_symlinks": broken,
        "matrix": matrix,
    }


def audit_mcp(home: Path) -> dict:
    claude_cfg = read_json_safe(home / ".claude.json")
    claude_servers = claude_cfg.get("mcpServers", {}) if isinstance(claude_cfg.get("mcpServers"), dict) else {}

    codex_toml = home / ".codex/config.toml"
    codex_servers = parse_toml_mcp_servers(codex_toml.read_text(encoding="utf-8")) if codex_toml.is_file() else {}

    agy_cfg = read_json_safe(home / ".gemini/config/mcp_config.json")
    agy_servers = agy_cfg.get("mcpServers", {}) if isinstance(agy_cfg.get("mcpServers"), dict) else {}

    all_names = sorted(set(claude_servers) | set(codex_servers) | set(agy_servers))
    servers_summary = {}
    for name in all_names:
        c_spec = codex_servers.get(name) or claude_servers.get(name) or agy_servers.get(name) or {}
        enabled = c_spec.get("enabled", True) if isinstance(c_spec, dict) else True
        in_claude = name in claude_servers
        in_codex = name in codex_servers and codex_servers[name].get("enabled", True) is not False
        in_agy = name in agy_servers
        servers_summary[name] = {
            "enabled": enabled,
            "shared_core": in_claude and in_codex,
            "claude": in_claude,
            "codex": in_codex,
            "agy": in_agy,
            "spec_redacted": redact_mapping(c_spec),
        }
    return {
        "servers": servers_summary,
    }


def audit_hooks(home: Path, memsearch_share: Path) -> dict:
    claude_settings = read_json_safe(home / ".claude/settings.json")
    codex_hooks = read_json_safe(home / ".codex/hooks.json")
    agy_hooks = read_json_safe(home / ".agents/hooks.json") or read_json_safe(home / ".gemini/config/hooks.json")

    claude_ok = bool(
        claude_settings.get("enabledPlugins", {}).get("memsearch@memsearch-plugins")
        and "SessionStart" in claude_settings.get("hooks", {})
    )
    codex_ok = all(
        ev in codex_hooks.get("hooks", {})
        for ev in ("SessionStart", "UserPromptSubmit", "Stop", "SessionEnd")
    )
    agy_mem = agy_hooks.get("memsearch", {}) if isinstance(agy_hooks.get("memsearch"), dict) else {}
    agy_ok = all(ev in agy_mem for ev in ("SessionStart", "PreInvocation", "Stop"))

    derive_sh = memsearch_share / "codex-plugin/scripts/derive-collection.sh"
    collection = ""
    if derive_sh.is_file():
        try:
            res = subprocess.run(
                ["bash", str(derive_sh), str(home)],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            collection = res.stdout.strip()
        except Exception:
            pass

    return {
        "shared_collection": collection,
        "platforms": {
            "claude": {"configured": claude_ok, "path": str(home / ".claude/settings.json")},
            "codex": {"configured": codex_ok, "path": str(home / ".codex/hooks.json")},
            "agy": {"configured": agy_ok, "path": str(home / ".agents/hooks.json")},
        },
    }


def sync_skills(home: Path, *, apply: bool) -> list[str]:
    """Synchronize skills across Claude Code, Codex, and Antigravity without duplicates.

    Topology:
    - Codex scans BOTH ~/.agents/skills and ~/.codex/skills.
    - Antigravity (AGY) scans ~/.agents/skills plus any paths in ~/.agents/skills.json.
    - Claude Code scans ~/.claude/skills (plus memsearch@memsearch-plugins).
    """
    roots = {
        "claude": home / ".claude/skills",
        "codex": home / ".codex/skills",
        "agy": home / ".agents/skills",
    }
    by_platform = {p: discover_skills(r) for p, r in roots.items()}
    has_claude_ms_plugin = claude_has_memsearch_plugin(home)

    canonical: dict[str, Path] = {}
    for p in ("claude", "codex", "agy"):
        for name, info in by_platform[p].items():
            if info["valid"] and name not in canonical:
                canonical[name] = Path(info["realpath"])

    actions: list[str] = []

    # 1. Ensure Claude Code has all portable skills (skipping memory-* if plugin is active)
    claude_root = roots["claude"]
    if apply:
        claude_root.mkdir(parents=True, exist_ok=True)
    for name, target in sorted(canonical.items()):
        if has_claude_ms_plugin and name in MEMSEARCH_PLUGIN_SKILLS:
            continue
        dest = claude_root / name
        if dest.exists() or dest.is_symlink():
            continue
        actions.append(f"[skills:claude] link {dest} -> {target}")
        if apply:
            dest.symlink_to(target)

    # 2. Ensure skills that are only in ~/.claude/skills (not in ~/.codex/skills or ~/.agents/skills)
    #    are linked into ~/.agents/skills so both Codex and AGY discover them once.
    agy_root = roots["agy"]
    if apply:
        agy_root.mkdir(parents=True, exist_ok=True)
    for name, target in sorted(canonical.items()):
        in_codex = name in by_platform["codex"] and by_platform["codex"][name]["valid"]
        in_agy = name in by_platform["agy"] and by_platform["agy"][name]["valid"]
        if not in_codex and not in_agy:
            dest = agy_root / name
            if not dest.exists() and not dest.is_symlink():
                actions.append(f"[skills:codex+agy] link {dest} -> {target}")
                if apply:
                    dest.symlink_to(target)

    # 3. Ensure ~/.agents/skills.json mounts ~/.codex/skills for Antigravity
    #    (excluding .system and any skill already in ~/.agents/skills) so AGY sees ~/.codex/skills
    #    without creating duplicate folders that Codex would double-load.
    skills_json_path = home / ".agents/skills.json"
    current_sj = read_json_safe(skills_json_path)
    desired_entry = {
        "path": "~/.codex/skills",
        "exclude": ["\\.system", "gscloud-api"],
    }
    entries = current_sj.get("entries", [])
    if not isinstance(entries, list) or desired_entry not in entries:
        actions.append(f"[skills:agy] register ~/.codex/skills in {skills_json_path}")
        if apply:
            new_entries = [e for e in (entries if isinstance(entries, list) else []) if isinstance(e, dict) and e.get("path") != "~/.codex/skills"]
            new_entries.append(desired_entry)
            current_sj["entries"] = new_entries
            write_json_atomic(skills_json_path, current_sj)

    return actions


def sync_mcp(home: Path, *, apply: bool, all_mcp: bool = False) -> list[str]:
    claude_path = home / ".claude.json"
    codex_toml = home / ".codex/config.toml"
    agy_path = home / ".gemini/config/mcp_config.json"

    claude_cfg = read_json_safe(claude_path)
    claude_servers = claude_cfg.get("mcpServers", {}) if isinstance(claude_cfg.get("mcpServers"), dict) else {}
    codex_servers = parse_toml_mcp_servers(codex_toml.read_text(encoding="utf-8")) if codex_toml.is_file() else {}
    agy_cfg = read_json_safe(agy_path)
    agy_servers = dict(agy_cfg.get("mcpServers", {})) if isinstance(agy_cfg.get("mcpServers"), dict) else {}

    # Default: sync active servers present in Codex (or both Codex & Claude); with --all-mcp, sync all
    sources = (codex_servers, claude_servers) if all_mcp else (codex_servers,)
    canonical: dict[str, dict] = {}
    for src in sources:
        for name, spec in src.items():
            if not isinstance(spec, dict):
                continue
            if spec.get("enabled") is False:
                continue
            if name not in canonical and ("command" in spec or "url" in spec):
                entry: dict[str, object] = {}
                if "command" in spec:
                    entry["command"] = spec["command"]
                if "args" in spec and isinstance(spec["args"], list):
                    entry["args"] = spec["args"]
                if "env" in spec and isinstance(spec["env"], dict):
                    entry["env"] = spec["env"]
                if "url" in spec:
                    entry["url"] = spec["url"]
                canonical[name] = entry

    actions: list[str] = []
    agy_changed = False
    for name, entry in sorted(canonical.items()):
        if agy_servers.get(name) != entry:
            actions.append(f"[mcp:agy] sync '{name}' to {agy_path}")
            agy_servers[name] = entry
            agy_changed = True

    if apply and agy_changed:
        agy_cfg["mcpServers"] = agy_servers
        write_json_atomic(agy_path, agy_cfg)

    return actions


def sync_hooks(home: Path, memsearch_share: Path, *, apply: bool) -> list[str]:
    actions: list[str] = []
    agy_hooks_path = home / ".agents/hooks.json"
    agy_hooks = read_json_safe(agy_hooks_path)
    hooks_py = memsearch_share / "antigravity-plugin/hooks.py"

    desired_memsearch = {
        "SessionStart": [
            {
                "type": "command",
                "command": f"python3 {hooks_py} SessionStart",
                "timeout": 30,
            }
        ],
        "PreInvocation": [
            {
                "type": "command",
                "command": f"python3 {hooks_py} PreInvocation",
                "timeout": 10,
            }
        ],
        "Stop": [
            {
                "type": "command",
                "command": f"python3 {hooks_py} Stop",
                "timeout": 30,
            }
        ],
    }

    if agy_hooks.get("memsearch") != desired_memsearch:
        actions.append(f"[hooks:agy] configure MemSearch hooks in {agy_hooks_path}")
        if apply:
            agy_hooks["memsearch"] = desired_memsearch
            write_json_atomic(agy_hooks_path, agy_hooks)

    return actions


def sync_rules(home: Path, *, apply: bool) -> list[str]:
    """Synchronize missing numbered rules from AGENTS.md into CLAUDE.md (with backup)."""
    claude_md = home / "CLAUDE.md"
    agents_md = home / "AGENTS.md"
    if not claude_md.is_file() or not agents_md.is_file():
        return []

    audit = audit_rules(home)
    if audit["in_sync"]:
        return []

    agents_txt = agents_md.read_text(encoding="utf-8")
    claude_txt = claude_md.read_text(encoding="utf-8")

    # Adapt AGENTS.md into CLAUDE.md conventions while preserving all rules 1..8
    adapted = agents_txt
    adapted = adapted.replace("~/.Codex/projects/-home-afonso/memory/", "~/.claude/projects/-home-afonso/memory/")
    adapted = adapted.replace("~/.Codex/", "~/.claude/")
    adapted = adapted.replace("~/.codex/skills/", "~/.claude/skills/")
    adapted = adapted.replace("(.codex/skills/", "(.claude/skills/")
    adapted = adapted.replace("`~/.agents/skills/{resume-facts,resume-tailor,parttime-ra,cover-letter,email-writing}`", "`~/.claude/skills/{resume-facts,resume-tailor,parttime-ra,cover-letter,email-writing}`")
    adapted = adapted.replace("`~/<项目>/.Codex/`", "`~/<项目>/.claude/`")
    adapted = adapted.replace("（父目录的 `AGENTS.md` 仍会被继承）", "（父目录的 `CLAUDE.md` 仍会被继承）")
    adapted = adapted.replace("AGENTS.md.bak-", "CLAUDE.md.bak-")

    if adapted == claude_txt:
        return []

    missing_str = ", ".join(x["id"] for x in audit["only_in_agents"])
    actions = [f"[rules:claude] sync rules ({missing_str}) from AGENTS.md to {claude_md}"]
    if apply:
        backup_dir = home / ".claude/backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        shutil.copy2(claude_md, backup_dir / f"CLAUDE.md.bak-{stamp}")
        claude_md.write_text(adapted, encoding="utf-8")
    return actions


def build_status_report(home: Path, memsearch_share: Path) -> dict:
    return {
        "home": str(home),
        "memsearch_share": str(memsearch_share),
        "rules": audit_rules(home),
        "skills": audit_skills(home),
        "mcp": audit_mcp(home),
        "hooks": audit_hooks(home, memsearch_share),
    }


def print_human_status(report: dict) -> None:
    rules = report["rules"]
    skills = report["skills"]
    mcp = report["mcp"]
    hooks = report["hooks"]

    print("=== 1. Rules (CLAUDE.md / AGENTS.md) ===")
    print(f"  CLAUDE.md: {'present' if rules['claude_md_exists'] else 'missing'} (rules: {', '.join(rules['claude_rule_ids']) or 'none'})")
    print(f"  AGENTS.md: {'present' if rules['agents_md_exists'] else 'missing'} (rules: {', '.join(rules['agents_rule_ids']) or 'none'})")
    if rules["in_sync"]:
        print("  Sync status: IN SYNC")
    else:
        if rules["only_in_agents"]:
            items = ", ".join(f"{x['id']} ({x['title']})" for x in rules["only_in_agents"])
            print(f"  Only in AGENTS.md: {items}")
        if rules["only_in_claude"]:
            items = ", ".join(f"{x['id']} ({x['title']})" for x in rules["only_in_claude"])
            print(f"  Only in CLAUDE.md: {items}")

    print("\n=== 2. Skills (Claude Code | Codex | Antigravity) ===")
    print(f"  Total portable skills: {skills['total_unique_skills']}")
    for p in ("claude", "codex", "agy"):
        missing = skills["missing"][p]
        print(f"  [{p}] missing ({len(missing)}): {', '.join(missing) if missing else 'none (all mounted)'}")

    print("\n=== 3. MCP Servers ===")
    for name, info in mcp["servers"].items():
        if not info["enabled"]:
            continue
        present = [p for p in ("claude", "codex", "agy") if info[p]]
        missing = [p for p in ("claude", "codex", "agy") if not info[p]]
        print(f"  {name}: active on [{', '.join(present)}]" + (f" | missing on [{', '.join(missing)}]" if missing else " | all 3 synced"))

    print("\n=== 4. MemSearch Hooks & Shared Collection ===")
    print(f"  Shared collection: {hooks['shared_collection'] or 'unknown'}")
    for p, info in hooks["platforms"].items():
        state = "OK" if info["configured"] else "MISSING"
        print(f"  [{p}] {state} ({info['path']})")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", default=str(Path.home()), help="Target home directory (default: ~)")
    parser.add_argument(
        "--memsearch-share",
        default=str(Path(__file__).resolve().parent),
        help="Path to ~/.local/share/memsearch",
    )
    sub = parser.add_subparsers(dest="cmd")

    p_status = sub.add_parser("status", help="Audit 3-way configuration & memory status")
    p_status.add_argument("--json", action="store_true", help="Output machine-readable JSON")

    p_sync = sub.add_parser("sync", help="Synchronize rules, skills, MCP servers, and MemSearch hooks across the 3 agents")
    p_sync.add_argument("--apply", action="store_true", help="Apply changes (default is dry-run)")
    p_sync.add_argument("--rules", action="store_true", help="Sync missing rules between AGENTS.md and CLAUDE.md")
    p_sync.add_argument("--skills", action="store_true", help="Sync skills across ~/.claude, ~/.codex, ~/.agents")
    p_sync.add_argument("--mcp", action="store_true", help="Sync MCP servers to ~/.gemini/config/mcp_config.json")
    p_sync.add_argument("--all-mcp", action="store_true", help="Include Claude-only MCP servers when syncing MCP")
    p_sync.add_argument("--hooks", action="store_true", help="Ensure AGY MemSearch hooks are configured")
    p_sync.add_argument("--json", action="store_true", help="Output JSON result")

    args = parser.parse_args(argv)
    home = Path(args.home).expanduser().resolve()
    memsearch_share = Path(args.memsearch_share).expanduser().resolve()

    if args.cmd in (None, "status"):
        report = build_status_report(home, memsearch_share)
        if getattr(args, "json", False):
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print_human_status(report)
        return 0

    if args.cmd == "sync":
        all_targets = not (args.rules or args.skills or args.mcp or args.hooks)
        actions: list[str] = []
        if all_targets or args.rules:
            actions.extend(sync_rules(home, apply=args.apply))
        if all_targets or args.skills:
            actions.extend(sync_skills(home, apply=args.apply))
        if all_targets or args.mcp:
            actions.extend(sync_mcp(home, apply=args.apply, all_mcp=args.all_mcp))
        if all_targets or args.hooks:
            actions.extend(sync_hooks(home, memsearch_share, apply=args.apply))

        if args.json:
            print(json.dumps({"applied": bool(args.apply), "actions": actions}, ensure_ascii=False, indent=2))
        else:
            mode = "APPLIED" if args.apply else "DRY-RUN"
            if not actions:
                print(f"[{mode}] All selected targets are already synchronized.")
            else:
                for act in actions:
                    print(f"[{mode}] {act}")
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
