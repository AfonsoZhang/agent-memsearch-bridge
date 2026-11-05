# Agent Bridge & Shared MemSearch Suite

Unified configuration, skill/MCP routing, and **MemSearch** persistent memory bridge across **Claude Code (`claude`)**, **OpenAI Codex CLI (`codex`)**, and **Google Antigravity (`agy`)**.

---

## Architecture

```mermaid
flowchart TB
    subgraph Agents["Three Coding Agents (Same Workspace)"]
        CC["Claude Code<br/>(~/.claude)"]
        CX["Codex CLI<br/>(~/.codex)"]
        AG["Antigravity (AGY)<br/>(~/.agents & ~/.gemini/config)"]
    end

    subgraph Bridge["bridge.py — 4-Pillar Config & Memory Sync"]
        R["1. Rules<br/>CLAUDE.md ↔ AGENTS.md"]
        S["2. Skills<br/>~/.claude/skills ↔ ~/.codex/skills ↔ ~/.agents/skills<br/>+ .agents/skills.json"]
        M["3. MCP Servers<br/>~/.claude.json ↔ ~/.codex/config.toml ↔ ~/.gemini/config/mcp_config.json"]
        H["4. Lifecycle Hooks<br/>SessionStart / Prompt / Stop / SessionEnd"]
    end

    subgraph Memory["Shared MemSearch Layer (~/.local/share/memsearch)"]
        AD["antigravity-plugin/hooks.py<br/>(AGY protojson adapter)"]
        CP["codex-plugin/hooks/*.sh<br/>(Stable hook runtime)"]
        LH["local-hooks/<br/>session-end.py | update_notice.py | verify.py"]
        CL["cleanup/<br/>run-if-due.sh → cleanup.sh → distill.py"]
        DB[("<project>/.memsearch/memory/YYYY-MM-DD.md<br/>+ Milvus Lite (~/.memsearch/milvus.db)")]
    end

    CC & CX & AG <--> Bridge
    H --> AD & CP & LH & CL
    AD --> CP & LH & CL
    CP & CL --> DB
```

---

## What It Solves

Official **MemSearch** ships plugins for Claude Code and Codex CLI, but:
1. **No official Antigravity (`agy`) adapter**: AGY uses a distinct `hooks.json` schema (`{"memsearch": {"SessionStart": [...], "PreInvocation": [...], "Stop": [...]}}`), camelCase protojson payloads (`workspacePaths`, `conversationId`, `transcriptPath`, `lastUserInput` wrapped in `<USER_REQUEST>`), `injectSteps` output contracts, and `USER_INPUT` / `PLANNER_RESPONSE` transcript JSONL records.
2. **Duplicate skill & config drift across 3 agents**:
   - Codex scans both `~/.agents/skills` and `~/.codex/skills`, whereas Antigravity scans `~/.agents/skills` (plus `.agents/skills.json` manifests), and Claude Code scans `~/.claude/skills` (plus marketplace plugins). Naively copying or symlinking all skills into every folder causes duplicate skill warnings in Codex and Claude Code.
   - `CLAUDE.md` and `AGENTS.md` routing rules, as well as MCP server definitions (`~/.claude.json`, `~/.codex/config.toml`, `~/.gemini/config/mcp_config.json`), easily drift out of sync.
3. **Long-term memory hygiene & safe process cleanup**:
   - Daily raw/summarized logs in `.memsearch/memory/YYYY-MM-DD.md` grow unbounded without periodic distillation and archival (`cleanup/`).
   - Orphaned background `memsearch watch` / `memsearch index` processes require PID-verified (`pidfd`) cleanup on session exit (`local-hooks/session-end.py`) without killing unrelated Milvus instances.

---

## Directory Layout

| Path | Purpose |
| :--- | :--- |
| [`bridge.py`](./bridge.py) | Zero-dependency Python 3.10+ CLI to audit (`status`) and synchronize (`sync`) Rules, Skills, MCP servers, and Hooks across Claude Code, Codex, and Antigravity. |
| [`antigravity-plugin/hooks.py`](./antigravity-plugin/hooks.py) | Antigravity (`agy`) lifecycle hook adapter (`SessionStart`, turn-deduplicated `PreInvocation`, and `Stop` transcript parser). |
| [`codex-plugin/`](./codex-plugin) | Stable-path MemSearch hook runtime (`session-start.sh`, `user-prompt-submit.sh`, `stop.sh`, `common.sh`, `derive-collection.sh`) with zero-model-call raw capture support when `plugins.codex.summarize.enabled = false`. |
| [`local-hooks/session-end.py`](./local-hooks/session-end.py) | Linux/WSL `pidfd`-verified `SessionEnd` cleanup hook that terminates only recorded `memsearch watch/index` processes for the current project. |
| [`local-hooks/update_notice.py`](./local-hooks/update_notice.py) | Non-blocking background CI status checker for the tracked MemSearch fork across `codex`, `claude`, and `agy`. |
| [`local-hooks/verify.py`](./local-hooks/verify.py) | 10-group offline verification suite (`verify-memsearch`) testing configuration, timeouts, syntax, Codex/Claude/AGY capture, process scope isolation, exit cleanup, and the 3-way bridge. |
| [`cleanup/`](./cleanup) | 7-day gated memory maintenance (`run-if-due.sh` → `cleanup.sh` → `distill.py`): distills logs older than 14 days into weekly digests (`memory/digest/`) and moves raw logs to `.memsearch/archive/`. |

---

## Three-Platform Hook Mapping

| Lifecycle Phase | Claude Code (`~/.claude/settings.json`) | Codex CLI (`~/.codex/hooks.json`) | Antigravity (`~/.agents/hooks.json`) |
| :--- | :--- | :--- | :--- |
| **Session Start** | `SessionStart` (`memsearch` plugin + `update_notice.py claude`) | `SessionStart` (`session-start.sh` + `run-if-due.sh` + `update_notice.py codex`) | `SessionStart` (`antigravity-plugin/hooks.py SessionStart` → status + recall context + `run-if-due.sh` + `update_notice.py agy`) |
| **Prompt / Turn Start** | `UserPromptSubmit` (`memsearch` plugin + `update_notice.py claude`) | `UserPromptSubmit` (`user-prompt-submit.sh` + `update_notice.py codex`) | `PreInvocation` (`antigravity-plugin/hooks.py PreInvocation` with per-turn `(conversationId, lastUserInput)` SHA-256 deduplication) |
| **Turn Stop (Capture)** | `Stop` (async Haiku summary) | `Stop` (`stop.sh` detached worker) | `Stop` (`antigravity-plugin/hooks.py Stop` → parses AGY `transcript_full.jsonl` → `stop.sh --worker`) |
| **Session End** | `SessionEnd` | `SessionEnd` (`local-hooks/session-end.py`) | Handled via orphan PID cleanup on next `SessionStart` |

---

## Usage

### 1. Audit 3-Way Status

```bash
python3 ~/.local/share/memsearch/bridge.py status
# Or machine-readable JSON (with automatic secret redaction):
python3 ~/.local/share/memsearch/bridge.py status --json
```

### 2. Synchronize Rules, Skills, MCP Servers, and Hooks

```bash
# Preview planned changes (dry-run):
python3 ~/.local/share/memsearch/bridge.py sync

# Apply synchronization across Claude Code, Codex, and Antigravity:
python3 ~/.local/share/memsearch/bridge.py sync --apply
```

### 3. Run the 10-Group Offline Verification Suite

```bash
python3 ~/.local/share/memsearch/local-hooks/verify.py
```

All tests run in isolated temporary directories with simulated model/CLI stubs and never touch live Milvus databases or external APIs.

---

## Antigravity (`agy`) Configuration Reference

### 1. Lifecycle Hooks (`~/.agents/hooks.json`)

```json
{
  "memsearch": {
    "SessionStart": [
      {
        "type": "command",
        "command": "python3 ~/.local/share/memsearch/antigravity-plugin/hooks.py SessionStart",
        "timeout": 30
      }
    ],
    "PreInvocation": [
      {
        "type": "command",
        "command": "python3 ~/.local/share/memsearch/antigravity-plugin/hooks.py PreInvocation",
        "timeout": 10
      }
    ],
    "Stop": [
      {
        "type": "command",
        "command": "python3 ~/.local/share/memsearch/antigravity-plugin/hooks.py Stop",
        "timeout": 30
      }
    ]
  }
}
```

### 2. Cross-Agent Skill Discovery (`~/.agents/skills.json`)

Mounts `~/.codex/skills` into Antigravity without creating duplicate directories inside `~/.agents/skills/` (which Codex would otherwise load twice):

```json
{
  "entries": [
    {
      "path": "~/.codex/skills",
      "exclude": ["\\.system", "gscloud-api"]
    }
  ]
}
```

---

## Acknowledgements & Upstream Notice

This project builds upon [**MemSearch (`zilliztech/memsearch`)**](https://github.com/zilliztech/memsearch) by Zilliz. Full credit goes to the MemSearch authors and maintainers for the underlying Markdown-first + Milvus/ONNX hybrid memory engine, CLI, and baseline Codex/Claude Code plugin scripts included under [`codex-plugin/`](./codex-plugin) and [`_shared/`](./_shared).

**Note to Upstream Maintainers (`zilliztech/memsearch`)**:
- If the upstream MemSearch team prefers that these bundled runtime scripts and multi-agent extensions not be hosted as a standalone public repository, I am happy to take down or archive this repository immediately upon request — provided that the **Google Antigravity (`agy`) plugin/hook integration** and cross-agent bridge improvements are merged into upstream `zilliztech/memsearch` with **collaborator** access / credit granted.
- **致上游 `zilliztech/memsearch` 维护团队**：本项目基于官方 MemSearch 构建并扩展了 Google Antigravity (`agy`) 生命周期钩子适配层与 Claude Code / Codex / AGY 三端配置同步桥接。若上游团队不希望本仓库单独公开托管，只需将 Antigravity (`agy`) 适配配置并入官方仓库并授予项目 **Collaborator** 权限，本人愿意随时配合下架本独立仓库。
