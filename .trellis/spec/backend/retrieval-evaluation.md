# Retrieval Evaluation

The supported release command is the read-only v2 CLI `eval`. It requires a prebuilt isolated Vault index, a versioned JSONL dataset and its manifest. For v1/v2 comparisons, use separately copied and indexed corpora with matching source bytes; never build an index inside a tracked fixture or production Vault during CI.

The evaluator drives the real five-tool stdio server and records dataset/Vault identity, ranking (Recall, Precision, MRR and nDCG), filter correctness, unanswered-query false positives, superseded false recall, contradiction-pair coverage, tier ordering, response budget and P95. Cases accept one query or up to three query variants; variants are sent as one `wiki_recall` call. A baseline comparison is valid only when dataset revision, corpus fingerprint and graph settings match.

For the v2.1 user latency acceptance, use a 10,000-Markdown raw corpus and 50 samples per operation: `wiki_recall` engine and stdio P95 ≤ 64 ms and ≤ 70 ms respectively; `wiki_upsert` engine and stdio P95 ≤ 36 ms and ≤ 44 ms respectively. These limits reflect the user's decision in item #151 (event `e1316`) and remain the acceptance targets.

The pytest test uses separate machine regression guards of 343/162/148/97 ms in engine recall, stdio recall, engine upsert, stdio upsert order. They are broad major-regression fences derived from observed high-water marks; passing them does not mean the user latency targets passed. The raw metadata fingerprint P95 is diagnostic only and has no hard threshold. Record all seven P95 values, environment, and results in the Phase 4/5 final-gate report. Synthetic benchmark success is not production release evidence.

`superseded_false_recall_rate` is superseded hits divided by all returned hits. `contradicts_paired_rate` is the share of tagged cases that return every relevant contradiction pair. `tier_order_ok` is the share of tagged cases that return all graded relevant pages in descending grade order.

The v2.1 synthetic fixture covers aliases and exact identifiers, multilingual query variants, supersedes suppression, contradiction pairs, model/observation/fact ordering, and negative queries. Synthetic fixtures prove only that evaluation runs; a missing or stale reviewed corpus keeps production quality **unproven**. The retired `bench` and `retrieval-eval` CLI commands are not aliases.

Anchors: `src/eval/bench.py`, `src/retrieval/retrieval_eval_dataset.py`, `src/retrieval/retrieval_eval_report.py`, `tests/app/test_cli.py`.
