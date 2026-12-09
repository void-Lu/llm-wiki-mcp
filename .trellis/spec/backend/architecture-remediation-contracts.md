# v1 Architecture Remediation (Retired)

This historical contract described the v1 page mutation coordinator, Query V2 execution context, repair ladder, navigation writer and retrieval store. Those implementations and their internal tests were removed in release 2.0.0.

Use the current contracts instead: [knowledge writes](./knowledge-compilation.md), [database ownership](./database-guidelines.md), [pending-commit recovery](./wiki-repair-and-bounded-logs.md), [retrieval evaluation](./retrieval-evaluation.md), and [error handling](./error-handling.md).

The retained safety goals are atomic facts, hash-based conflict protection, rebuildable projections and explicit recovery. v1 symbol and file paths in archived ADRs remain historical references and must not be restored as compatibility shims.
