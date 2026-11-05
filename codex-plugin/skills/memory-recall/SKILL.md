---
name: memory-recall
description: "Recall past sessions with MemSearch hybrid search, project scope, time-aware evidence checks, and entity/link follow-up. Use for past decisions, debugging history, project knowledge, and questions about what changed or still applies; also when `[memsearch] Memory available` hints make historical context relevant. Distinguish current facts from historical or superseded records. Skip purely current code-state questions (use Read/Grep), today's ephemeral work, or requests to ignore memory."
---

Retrieve relevant memories, checking their project, time and applicability before using them. Native `memsearch search` already combines dense vectors and BM25 with RRF. Entity and time checks below extend that workflow; they do not add a graph database or change the index.

## Frame the query

Infer these from the question and conversation; ask only when an unresolved ambiguity would change the answer:

- **Scope:** current project, a named project, or an explicitly requested comparison across projects.
- **Intent:** current state (现在/目前), historical state (当时/之前), or change/reason (何时改了/为什么). A historical question must retain the old evidence.
- **Time:** resolve relative periods to dates using the user's timezone. Separate when an event happened from when it was recorded.
- **Entities:** exact project names, people, components, config keys, paths or commands that disambiguate the topic. Keep useful literal identifiers in the query.

## Project collection

For the current project, derive the collection using the same rules as the hooks:
```
bash -c 'if [ -n "${MEMSEARCH_DIR:-}" ]; then bash __INSTALL_DIR__/scripts/derive-collection.sh "$MEMSEARCH_DIR"; else root=$(git rev-parse --show-toplevel 2>/dev/null || true); if [ -n "$root" ]; then bash __INSTALL_DIR__/scripts/derive-collection.sh "$root"; else bash __INSTALL_DIR__/scripts/derive-collection.sh; fi; fi'
```

For a named project with its own memory collection, pass its known directory to `bash __INSTALL_DIR__/scripts/derive-collection.sh <project_dir>`. A topic mentioned inside a home-directory journal is not a separate collection: search the existing shared collection with that topic's identifiers. Do not silently fall back to another collection when one is missing or empty.

Use `--source-prefix <known_memory_source_path>` only to restrict an actual indexed source, not a code directory merely mentioned in a memory. Keep collections separate in cross-project results. Run database search/expand calls sequentially with Milvus Lite to avoid its file lock.

## Retrieve and follow relationships

1. Run `memsearch search "<topic plus useful exact identifiers>" --top-k 5 --json-output --collection <collection>`; use `uvx memsearch` if the CLI is missing. For time constraints, current-state checks or comparisons, fetch up to 20 candidates before narrowing to the 3–5 useful chunks. Do not treat the score as factual confidence.

2. Expand relevant hits with `memsearch expand <chunk_hash> --collection <collection>`. If that fails, read the returned source and line range directly. Inspect surrounding headings and explicit dates. If indexed content differs from the current file, use the file and note the index discrepancy when it matters.

3. When a relationship, cause or change is needed, follow one hop from a relevant hit: an explicit `[[memory-link]]`, source path, transcript anchor, or a named entity plus the specific relation (e.g. `memsearch 蒸馏模型 替换 DeepSeek MiMo`). Use only identifiers present in the question or evidence; resolve relative links from their source, checking the target exists. A shared entity establishes a candidate relationship, not causation or proof that one fact supersedes another.

4. If relevant exact terms were missed, use `rg -n -F` within the selected memory source directories, then read the matching section. This is also the fallback when database search is unavailable; report that limitation. Do not interpret an empty filtered top-k as proof of no memory: try a focused query or inspect the relevant dated journals/digest sections first.

For a transcript deep dive, run `bash __INSTALL_DIR__/scripts/parse-rollout.sh <rollout_path>` or inspect the indicated source for other anchor formats (`transcript:` + `turn:`, `db:`, etc.). Prefer original user statements and observed outcomes over a summary of an assistant's proposal.

## Time and applicability

- A `YYYY-MM-DD.md` filename dates the journal entry; an explicit event/effective date in the text dates the fact. In weekly digests, use the original daily section (e.g. `摘要自 2026-07-13.md`), not just the digest week. A rollout path can date the start of a resumed session, not the turn being recalled. File modification times and metadata `modified` fields do not prove when a fact became true.
- Apply a requested event-time window to the event date when known. Record-date filtering alone cannot establish that an older preference was still valid during that window. Keep undated evidence marked uncertain instead of assigning a guessed date.
- **Current state:** check for explicit corrections, replacements or deprecation concerning the same entity and scope. Verify changeable settings against resolved configuration/code when accessible, following the active provider or execution path rather than an unused setting. Recency alone does not invalidate an older fact, and an unlabelled record is not automatically current.
- **Historical state:** retain superseded evidence that applied at the requested time; distinguish what was true then from later corrections. For a change question, show the before/after evidence and effective dates when available.
- Classify applicability only as far as evidence supports: current/verified, historical, explicitly superseded, or unresolved. A plan is not a completed change. If two records conflict without a clear resolution, disclose the conflict; do not invent a winner or rewrite the memory during recall.

Example: suppose a July 13 digest names model A and a July 30 replacement record names B. For “现在用什么模型”, verify the active configuration; for “七月十三日用什么”, use the evidence valid then; for “为什么换了”, follow the replacement record or transcript. One high-ranking old hit cannot answer all three.

## When unsure what to search

If the user's question is vague or you can't form a concrete search query, explore the raw markdown first — it is the source of truth for memory:

- `MDIR="${MEMSEARCH_DIR:-$(git rev-parse --show-toplevel 2>/dev/null || pwd)/.memsearch}"; ls -t "$MDIR/memory/" | head -10` — recent daily logs
- `rg -n '^#{2,3} ' <selected_memory_directory> -g '*.md'` — session and digest headings
- `MDIR="${MEMSEARCH_DIR:-$(git rev-parse --show-toplevel 2>/dev/null || pwd)/.memsearch}"; cat "$MDIR/memory/<YYYY-MM-DD>.md"` — read a specific day

Once a concrete topic jumps out, go back to `memsearch search` with a specific query.

## Output

Return the relevant answer with source references and dates. Mention project scope, historical status, supersession or uncertainty when they affect the answer; do not dump the query plan or every candidate. Deduplicate the same event repeated in a journal and digest.

If nothing relevant is found after scoped follow-up, say so. Distinguish missing evidence from a failed search, an unindexed source or an unresolved conflict.
