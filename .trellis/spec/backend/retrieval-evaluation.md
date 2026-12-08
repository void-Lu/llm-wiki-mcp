# Retrieval Evaluation

The supported release command is the read-only v2 CLI `eval`. It requires a prebuilt isolated Vault index, a versioned JSONL dataset and its manifest. For v1/v2 comparisons, use separately copied and indexed corpora with matching source bytes; never build an index inside a tracked fixture or production Vault during CI.

The evaluator drives the real five-tool stdio server and records dataset/Vault identity, ranking (Recall, Precision, MRR and nDCG), filter correctness, unanswered-query false positives, response budget and P95. A baseline comparison is valid only when dataset revision, corpus fingerprint and graph settings match.

Synthetic fixtures prove only that evaluation runs. A missing or stale reviewed corpus keeps production quality **unproven**. The retired `bench` and `retrieval-eval` CLI commands are not aliases.

Anchors: `src/eval/bench.py`, `src/retrieval/retrieval_eval_dataset.py`, `src/retrieval/retrieval_eval_report.py`, `tests/app/test_cli.py`.
