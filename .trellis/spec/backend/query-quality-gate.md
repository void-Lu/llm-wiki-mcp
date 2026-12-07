# wiki_query 规则质量门禁（Query V2 page-level admission policy）

## Problem Statement

在弱性能机器上，`wiki_query` 的 lexical-only 默认路径会把"词面命中但与问题不相关"的页面返回给调用方：

- 检索候选的 `score` 混合了主路径 RRF、relaxed/raw BM25+bonus、coverage fusion、graph/discovery 等不同语义，无法用一个全局绝对阈值过滤无关结果。
- no-answer 查询可能返回低分无关页面，调用方（后续 LLM）无法区分"低置信"与"无关"。
- embedding/模型方案受硬件与无网络约束，不能成为必选前提。

## Solution

在 Query V2 完整召回与 fallback 之后、公开 `results`/context 投影之前，加入一个 page-level 的**规则 + 分数质量门禁**（admission policy）：

- 按 `score_family`、effective scope、source kind、语言分片和 fallback reason 分桶校准阈值，使用 branch-relative 分数、rank/margin、term coverage、exact/title/independent signal 组合判定，不使用跨来源裸 `score >= T`。
- 以 `off | shadow | enforce` 三态运行：shadow 只记录有界统计与稳定 reason code，不改变公共响应；enforce 阶段 fail-open，全拒绝时返回 baseline 原结果。
- 配置与阈值属于不可变 runtime snapshot 和校准 revision，不进入 `wiki_query` 公共参数。

（本 spec 覆盖规则门禁；Cross-Encoder reranker/NLI 是后续独立实验，见 Out of Scope。）

## User Stories

1. 作为 MCP 调用方，我希望 `wiki_query` 返回的结果中不包含词面命中但与问题无关的页面，以便减少后续 LLM 的上下文噪声。
2. 作为 MCP 调用方，我希望 no-answer 查询不会被低分无关结果污染，以便信任"返回了结果"这一信号。
3. 作为 MCP 调用方，我希望门禁上线前后 `no_results`、`discovery_only`、index unavailable、超时/取消的公共语义完全不变，以便客户端逻辑不因门禁而破坏。
4. 作为 MCP 调用方，我希望 `off` 模式下公共响应与门禁存在前逐字段一致，以便安全回滚。
5. 作为 wiki 维护者，我希望门禁以 `off | shadow | enforce` 三态运行，以便先观测后启用。
6. 作为 wiki 维护者，我希望 shadow 模式只记录聚合计数和分桶统计，不改变任何公共结果，以便零风险收集证据。
7. 作为 wiki 维护者，我希望 enforce 全部拒绝时 fail-open 返回 baseline 并记录 `gate_would_suppress_all`，以便门禁 bug 不会造成召回中断。
8. 作为 wiki 维护者，我希望每个候选的接受/拒绝都携带稳定 snake_case 的 `gate_*` reason code，以便诊断和评测聚合。
9. 作为 wiki 维护者，我希望阈值按 score family/scope/语言/fallback reason 分桶校准，以便不同召回分支的分数分布不被混为一谈。
10. 作为 wiki 维护者，我希望校准 revision 与 dataset id/revision、vault fingerprint、ranking version、runtime provenance 一起冻结，以便任何比较都有可解释 identity。
11. 作为 wiki 维护者，我希望分桶样本不足时按文档化 backoff 回退更宽的桶，仍不足则 fail-open，以便没有数据时不猜测阈值。
12. 作为 wiki 维护者，我希望唯一/首名候选有 top1 rescue 保护，以便门禁不会清空本应保留的最佳答案。
13. 作为 wiki 维护者，我希望 hard filter（scope、project、type、tags、path prefix、lifecycle、source-index、authority）永不被分数放行，以便资格边界保持硬约束。
14. 作为 wiki 维护者，我希望 fallback 决策表和 fallback envelope 不被门禁复制或改写，以便恢复语义保持单一 owner。
15. 作为 wiki 维护者，我希望 discovery/entity batch 结果不被普通质量门禁改写，以便 discovery 语义独立。
16. 作为弱机器部署者，我希望门禁不引入模型、embedding、网络或常驻内存依赖，以便在纯 lexical 环境运行。
17. 作为弱机器部署者，我希望 shadow 模式的额外 CPU/延迟可测量且有界，以便评估启用成本。
18. 作为检索评测维护者，我希望 shadow 统计通过显式 whitelist 扩展进入 retrieval-eval 报告，以便不被静默丢弃。
19. 作为检索评测维护者，我希望评测保持只读（不写 index/vault/telemetry），以便门禁实验不污染生产状态。
20. 作为检索评测维护者，我希望报告 Recall/Precision/MRR/nDCG、no-answer FP、false suppression、rank churn、filter correctness 与 P95，以便全面评估门禁收益与伤害。
21. 作为检索评测维护者，我希望 holdout 满足最小样本判据（≥30 case，其中 no-answer ≥10、hard-negative ≥10）才做单点阈值验证，否则降级为 canary 观察，以便小样本不产生虚假通过结论。
22. 作为隐私负责者，我希望 public telemetry 和报告不泄漏 query 正文、绝对路径、passage 内容，以便门禁诊断不扩大暴露面。
23. 作为 MCP 客户端，我希望 gate 配置不出现在 `wiki_query` 公共参数中，以便公共契约保持最小面。
24. 作为 wiki 维护者，我希望同一输入下门禁决策完全确定（重复运行结果一致），以便回归测试可依赖。

## Implementation Decisions

- **新增规则门禁纯策略模块**：输入执行上下文封存前的候选视图，先构造冻结候选特征（score family、branch、rank/margin、term coverage、exact/title/independent signals、fallback reason、authority），输出 `accepted_selected` 派生列表 + 有界摘要 + reason codes。消费方为 query pipeline 投影与评测 replay adapter 两个真实入口（符合 ADR-0014 "两个真实消费方才建 real seam" 判据）；纯函数形态与现有 recall policy/recovery 决策表模式一致。
- **Seam 位置**：完整 fallback/recovery、page dedup、adaptive expansion 之后，public top_k/`additional_results`/context pack 投影之前，并在 `QueryExecutionContext.outcome()` 封存之前完成。discovery/batch 继续消费原始 selected。不得在 strict FTS 后、filters/eligibility 前、context pack 后介入。
- **score_family 派生**：至少区分 `main_rrf`、`wiki_relaxed`、`raw_recovery`、`coverage_fusion`、`graph_extension`。阈值桶为 `(score_family, effective_scope, source_kind, language_bucket, retrieval_mode)`；校准必须使用内部 effective scope（`scope=auto` 时 public pipeline 记录的是请求值）。
- **Reason code 词汇**：`gate_keep_*`（保留）、`gate_reject_*`（拒绝）、`gate_fail_open_*`（不强制）、整体状态 `gate_off/gate_shadow/gate_enforced/gate_all_rejected`、全拒绝观察码 `gate_would_suppress_all`。稳定 snake_case，不含正文/路径/query。
- **三态配置**：`off | shadow | enforce` 与 policy/calibration revision 属于 ConfigRegistry typed runtime snapshot；不加入 `wiki_query` 公共参数（遵守 ADR-0013 的 MCP 边界纪律）。
- **全拒绝语义（2026-08-18 已确认）**：enforce 全拒绝时 fail-open 返回 baseline 并记录 `gate_would_suppress_all`；不引入 `insufficient_evidence` 公共结果码，显式拒答保留为未来选项（启用前需 schema/客户端/MCP adapter/report whitelist/评测契约评审）。
- **阈值来源**：校准 artifact 而非源码常量；绑定 dataset revision、vault fingerprint、ranking policy version、runtime provenance、feature schema 和 config hash。
- **召回保护规则**：完整 recovery 先于 gate；不做全词覆盖硬门槛（CJK-only 无 Latin 缺口）；page-level 决策（先 dedup 再 gate）；graph-only 与低样本 raw 默认 shadow 保留；top1 rescue；raw 无 coverage 缺口才可拒。
- **公共摘要是 schema 扩展点**：`pipeline.quality_gate` 有界字段（policy_version、mode、status、candidate/accepted/rejected counts、score_family_counts、reason_counts、low_sample_buckets、fail_open）；report whitelist（pipeline 安全投影）必须显式扩展，否则 shadow 统计被静默丢弃。
- **fallback envelope 一致性**：enforce 过滤 raw 候选时 `allowed_source_paths` 公共投影应与 accepted raw path 相交；fallback level/reason 不被 gate 伪造。
- **ranking version**：enforce 改变公共可见结果时必须提升 ranking version 并重做 frozen baseline。
- **复用既有约束**：同一次 `QueryCorpusSnapshot`、统一 `assemble_recovery`、评测只读、无隐式 index build/update。

### Implemented runtime and report contract (2026-08-18)

The following is the contract implemented by the current Query V2 seam; future changes must preserve it or update this section and its tests together.

#### Runtime payload and signatures

- `QualityGateSettings` accepts only `off`, `shadow`, or `enforce`; policy and calibration identity are runtime configuration, never public `wiki_query` parameters.
- `QualityGateSettings.artifact_path` is an optional vault profile value. The raw configured string is preserved by `public_status` and `write_global_config`; the Query V2 consumer resolves a relative value against the resolved vault root and accepts an absolute value without exposing the resolved path publicly. An absent or blank value preserves the keep-all, no-artifact behavior.
- When `artifact_path` is configured, `_quality_gate_evaluation` loads one immutable `CalibrationLoadView` snapshot with `load_calibration_artifact_once` and passes that view through the calibration owner's `for_feature` protocol to `evaluate_quality_gate` in both shadow and enforce modes. A missing, corrupt, policy-mismatched, or identity-mismatched artifact remains fail-open: candidates are kept, `gate_fail_open_policy_missing` is used for bounded decision counts, and the loader diagnostic is retained only as a safe `low_sample_buckets` token.
- The pipeline-internal evaluation returns a bounded summary plus an accepted projection. The public `pipeline.quality_gate` summary contains `policy_version`, `mode`, `status`, `candidate_count`, `accepted_count`, `rejected_count`, `score_family_counts`, `reason_counts`, `low_sample_buckets`, and `fail_open`; `calibration_revision` and `selection_counts` are optional extensions when calibration data is present.
- Stable status values are `gate_off`, `gate_shadow`, `gate_enforced`, `gate_unavailable`, and `gate_all_rejected`. `gate_would_suppress_all` is an observation/reason code, not a public result error code.
- In enforce mode, the accepted projection preserves baseline order, requested `top_k`, `additional_results`, and context/additional payload shape. If a non-empty baseline would become empty, the baseline is returned with `gate_would_suppress_all` and fail-open state.
- The evaluation `EngineQueryAdapter` consumes the same immutable `EvaluationRuntimeSnapshot` as the MCP adapter and forwards its quality-gate settings into Query V2. The report owner assembles the quality-gate metric projection and identity; `retrieval_eval` must not hand-build a second gate schema.
- Report metadata carries gate policy/config identity and calibration revision when declared. `quality_gate_config_hash` is derived from the canonical mode/policy/calibration configuration; report ranking identity is derived from observed public pipeline ranking versions and becomes `mixed-ranking-versions` when a run mixes versions.

#### Validation and failure matrix

| Situation | Public result | Gate summary / report decision |
| --- | --- | --- |
| `off` | Field-identical baseline | No quality-gate public summary is required; no public ranking change |
| `shadow` | Field-identical baseline | Bounded observation only; report may compute gate metrics |
| `enforce`, some accepted | Accepted pages in baseline order | `gate_enforced`; ranking identity changes when public results change |
| `enforce`, all rejected from non-empty baseline | Baseline unchanged | `gate_all_rejected`, `gate_would_suppress_all`, fail-open |
| Gate exception, missing threshold, or insufficient calibration | Baseline unchanged | `gate_unavailable`/fail-open; never fabricate an empty result |
| Holdout identity or minimum-sample mismatch | No production promotion | Report status is `unproven`; keep shadow/default-off |

Hard filters, fallback envelope semantics, discovery-only results, index-unavailable results, no-results, and cancellation/timeout semantics remain owned by their existing layers and must not be manufactured by the gate.

#### Good / base / bad examples

- Good: compare reports only when dataset revision, vault fingerprint, ranking version, gate policy/config identity, and calibration revision are compatible; otherwise return `unproven`.
- Base: a missing or low-sample threshold bucket follows the documented backoff and remains fail-open when no valid view exists.
- Bad: infer a threshold from aggregate counts, compare raw scores across score families, mutate frozen `cases.manifest`/`split`, or delete every public result when `accepted_selected` is empty.

#### Tests required for changes

- Pure policy tests cover family derivation, stable reason codes, hard-filter protection, top-1 rescue, low-sample backoff, and all-rejected fail-open.
- Query V2 integration tests cover off/shadow field identity, enforce projection/order/slicing, fallback path intersection, no-result/discovery/index/cancellation semantics, and rollback.
- Evaluation tests cover false suppression, no-answer `would_accept`, rank churn, reason/family buckets, report identity mismatch -> `unproven`, off -> `None`, JSON/Markdown safety, and read-only side effects.
- Calibration/CLI tests cover artifact identity, parser/loader/generator boundaries, and fail-open behavior.

### Policy foundation contract (v0)

- `src/retrieval/query_quality_policy.py` is a pure policy owner. It may consume
  a frozen candidate mapping or `CandidateFeature`, but it must not import a
  retrieval store, snapshot, server, executor, runtime configuration, or
  calibration artifact.
- Mapping extraction is constrained to the canonical `candidate_items.py`
  vocabulary (`CANDIDATE_CORE_KEYS` plus `FUSION_KEYS`) and the bounded passage-hit
  fields needed for page identity/source metadata. Legacy aliases such as
  `exact_match`, mapping-side branch/fallback names, absolute score-family
  overrides, and alternate coverage/rank keys are not inputs. Entity-batch
  entries remain a separate shape and are not sent through this page-level gate.
- The bounded passage-hit vocabulary is derived from `dataclasses.fields(PassageHit)`
  at module load time; do not hand-maintain a parallel hit-key set. The policy
  regression suite must assert that the derived set matches the dataclass fields.
- The feature record keeps page path, branch-local score/rank/margin, term
  coverage, exact/identifier/phrase/title/independent signals, fallback
  level/reason, authority, source kind, effective scope, language bucket, and
  retrieval mode. `scope=auto` is never stored as a calibration bucket; the
  caller must provide or the candidate must carry the internal effective scope.
- The pure seams are `derive_score_family`,
  `build_candidate_features`, and `evaluate_quality_policy`. The latter is
  keep-all in v0: every candidate is accepted and receives exactly one stable
  reason code. Rejection and fail-open codes are vocabulary-only interfaces
  until calibration supplies thresholds.
- The five family derivation rules are branch-local: coverage fields identify
  `coverage_fusion`, an explicit relaxed branch identifies `wiki_relaxed`, raw
  source/fallback candidates identify `raw_recovery`, graph-only candidates
  without FTS/vector/title rank identify `graph_extension`, and the remaining
  main fusion candidates identify `main_rrf`.
- The keep reason priority is exact/identifier, phrase, term coverage (raw
  coverage uses `gate_keep_raw_coverage`), graph support, multi-signal, top-1
  rescue, then `gate_keep_default`. Summary output contains only bounded counts
  by family and reason; it must not contain query text, page paths, body text,
  or fallback envelope details.

## Testing Decisions

- **好测试只测外部行为**：公共 envelope 的不变性/过滤正确性、reason code 稳定性、确定性、空结果语义分层；不测内部打分权重等实现细节。
- **Seam 1（最高，已有）-- `run_query_v2` 公共 envelope 集成测试**：`off`/`shadow` 下公共 results/pipeline/code 逐字段不变；`enforce` 只过滤 accepted page 且保持原顺序/top_k/additional slice；`no_results`/`discovery_only`/index unavailable/超时取消四类语义不被 gate 吞掉；全拒绝 fail-open。先例：`tests/retrieval/test_query_pipeline.py`、`test_run_query_v2.py` 的 no-result 分层回归。
- **Seam 2（新，唯一新增）-- 规则门禁纯策略函数直调**：decision-table 风格穷举（hard filter 永不放行、active/raw 分数不跨 branch 比较、同页 dedup、top-1 强证据保护、`gate_would_suppress_all` fail-open、理由码稳定、低样本 backoff）。先例：`test_query_recovery.py` 的 decision-table 穷举、`test_query_recall_policy.py` 的 coverage/adaptive 规则测试。
- **Seam 3（已有）-- 评测报告安全投影**：whitelist 显式扩展后才包含 quality_gate 统计；断言不泄漏正文/路径/query。先例：`test_retrieval_eval_report.py`。
- **验收门槛**：相对同 identity baseline，Recall/nDCG 回退 ≤0.02、no-answer FP ≤0.05、filter correctness = 1、P95 增长 ≤10%、false suppression 在预算内；缺冻结 identity 或 holdout 证据时状态为 `unproven` 而非 pass。
- 只读性/副作用沿用现有 retrieval fixture 的 side-effect 检查。

## Out of Scope

- Cross-Encoder reranker / NLI 的生产接入（后续独立实验；组合顺序已定：`rerank -> page selection/recovery -> rule gate -> public projection`，reranker 分数只作门禁单个校准 signal）。
- `insufficient_evidence` 公共结果码与显式拒答。
- 独立 LLM verifier、答案 claim-level faithfulness 审核。
- 网络搜索、远程知识源、query-time 模型下载。
- 修改召回/fallback/graph 逻辑或候选上限。
- 索引 schema、vector index 生命周期变更。

## Further Notes

- 决策与依据来源：任务 `08-18-wiki-query-retrieval-quality-wayfinder` 的四份 research（Query V2 契约、规则门禁、本地 reranker/NLI、对比与 rollout）；产品决策"第一版 fail-open、不公开 insufficient_evidence"已于 2026-08-18 由用户确认。
- 历史评测产物（fixture、v2_40、real-vault）identity 不一致，只能作方向性参考；正式结论需按当前 fingerprint/ranking version 重跑。
- holdout 最小样本判据：≥30 case、no-answer ≥10、hard-negative/near-match ≥10；不满足时首轮 enforce 决策降级为"方向性结论 + canary 累计观察"。
- 小样本功效限制：20–24 case 的 holdout 上 no-answer FP 类比例指标 1 次误命中即超门槛，不能作单点通过/失败判定。
