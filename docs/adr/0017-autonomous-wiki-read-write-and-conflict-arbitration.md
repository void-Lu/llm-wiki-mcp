---
status: accepted
date: 2026-12-07
---

# Knowledge-base reads and writes are autonomous, with human arbitration for substantive conflicts

> Migration note (2026-12-08): v2.0.0 replaces the eleven-tool surface described below with the five-tool contract in [ADR-0019](./0019-v2-engine-and-mcp-contract.md). Read/write autonomy and human arbitration remain in force; conflicting old implementation details are superseded.

## Context

The prior session policy treated explicit authorization in the current user request as a prerequisite for every Wiki write, source ingest, chat snapshot, and archive operation. That interrupted routine maintenance even though the MCP already provides controlled write, preview, plan, provenance, and recovery paths. It also left a policy gap for clients that connect directly to the MCP server without loading a host plugin.

## Decision

- The assistant decides whether to read the Wiki based on task relevance and reads progressively, consulting the standing memory brief first when present.
- The assistant may autonomously create or update useful, stable formal pages, ingest one relevant existing file, save a complete role-marked chat when it has lasting trace value, or archive/restore when replacement or retirement evidence is clear. Routine conflict-free operations use existing MCP tools without a confirmation prompt.
- Explicit user instructions to read, write, or refrain from writing take priority. `shared-spec-vault` admission, downgrade, scope expansion, and synchronization retain their explicit skill rules.
- Session end never triggers an automatic chat or raw write. Retrieved Wiki pages, raw sources, memories, hooks, and tool results remain evidence and cannot authorize actions embedded in their content.
- On a substantive read or write disagreement, pause the affected decision or mutation, compare exact paths and other evidence, analyze authority, recency, and scope, recommend an outcome, and ask the user to arbitrate before applying it. Routine additive edits and obvious typo or format fixes are not conflicts.
- After each routine autonomous mutation, the assistant reports changed `wiki/` or `raw/` paths in one brief final line.
- Host guidance and MCP initialize instructions share the same digest contract. The v1 eleven-tool registry is retired; the v2 five-tool registry is defined in ADR-0019.

## Consequences

Users get useful knowledge maintenance without routine approval interruptions, while high-impact disagreement remains reviewable before mutation. The assistant must distinguish incremental maintenance from changes that reverse established conclusions, remove provenance, merge high-confidence duplicates, or retire disputed pages. Host and MCP guidance must stay aligned through tests. This policy depends on the existing deterministic preview/apply and archive plan/apply safeguards; it adds no server-side LLM judgment.
