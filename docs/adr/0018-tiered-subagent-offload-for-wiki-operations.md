---
status: accepted
date: 2026-12-07
---

# Tiered subagent delegation for Wiki operations

> The routing policy remains accepted. The v2 five-tool contract and transaction behavior in [ADR-0019](./0019-v2-engine-and-mcp-contract.md) supersede references here to v1 preview/apply tool names.

## Context

Heavy Wiki reads and writes can bring long page bodies, query noise, and update previews into the main agent's context. Delegating every operation adds avoidable startup cost and cannot preserve a complete visible conversation snapshot. Host support for MCP-enabled subagents and model selection also varies.

MCP Sampling was considered and declined because support for `sampling/createMessage` varies across the five hosts and is not a dependable cross-host capability. It would also move model calls, token cost, and prompt-injection exposure into the MCP server, conflicting with ADR-0017's deterministic, zero-LLM server boundary.

## Decision

- Keep lightweight status, brief-memory and focused reads, complete role-marked chat snapshots, high-impact archive/restore decisions, and substantive conflict analysis and user arbitration in the main agent.
- Complete routine single-point reads and writes in one MCP round trip. Delegate only work spanning more than three pages, and only when the host and subagent can access `llm-wiki`.
- For high-impact archive/restore work, the main agent retains the target, replacement, and retirement decisions. When useful, it may delegate multi-page dependency and reference lookup to a suitable subagent as evidence gathering; the subagent does not decide whether to archive or restore.
- In the main agent, prefer a fast/lightweight subagent for iterative or paginated reads, multiple or long pages, large-file ingestion, external-material compilation, and mechanical updates to existing long pages spanning more than three pages. Delegate only when the host can select a lightweight model and the subagent can access `llm-wiki`; otherwise use MCP directly. Do not hardcode vendor model IDs.
- For writes, the main agent supplies distilled facts, scope conditions, and exact source paths. A subagent may preview and apply only a conflict-free change. Any substantive conflict or preview risk signal requires stopping without applying and returning exact paths and evidence for main-agent analysis and user arbitration.
- A subagent calls MCP directly and never spawns another. It returns structured conclusions, public locators, source references, and conflict signals while keeping large raw bodies and diffs in its context.
- Keep the v2 public MCP surface to `wiki_recall`, `wiki_get`, `wiki_upsert`, `wiki_list`, and `wiki_spec`; keep the server deterministic with no LLM/Sampling calls. Carry the same concise routing digest in SessionStart guidance and MCP initialize instructions; include the matching host guidance in DSH's existing `agent/created` prompt section.

## Consequences

- Hosts with suitable subagent support can keep heavy Wiki payloads out of the main context. Other hosts continue to work through direct MCP calls.
- The routing is guidance, not a server-side enforcement boundary; it depends on the main agent following host capabilities and the published policy.
- Conflict ownership remains with the main agent, and all public write safety checks continue through existing preview/apply tools.
- Host bundles remain model-agnostic and need no host-specific subagent manifest.
