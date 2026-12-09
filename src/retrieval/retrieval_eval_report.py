"""Small ranking metrics shared by the v2 stdio evaluator."""

from __future__ import annotations

import math
from collections.abc import Sequence

from retrieval.retrieval_eval_dataset import Relevance, RetrievalEvalError


def calculate_ranking_metrics(
    ranked_paths: Sequence[str],
    relevant: Sequence[Relevance],
    *,
    top_k: int = 10,
) -> dict[str, float | int | None]:
    """Calculate page-deduplicated Recall, Precision, MRR and nDCG."""

    if top_k <= 0:
        raise RetrievalEvalError("invalid_top_k", "top_k must be greater than zero")
    grades = {item.path: item.grade for item in relevant}
    ranked = list(dict.fromkeys(ranked_paths))[:top_k]
    hits = [path for path in ranked if path in grades]
    if not grades:
        return {"recall": None, "precision": None, "mrr": None, "ndcg": None, "hits": 0, "relevant_total": 0}

    first_rank = next((rank for rank, path in enumerate(ranked, 1) if path in grades), None)
    dcg = sum((2**grades[path] - 1) / math.log2(rank + 1)
              for rank, path in enumerate(ranked, 1) if path in grades)
    ideal_grades = sorted(grades.values(), reverse=True)[:top_k]
    ideal_dcg = sum((2**grade - 1) / math.log2(rank + 1)
                    for rank, grade in enumerate(ideal_grades, 1))
    return {
        "recall": len(hits) / len(grades),
        "precision": len(hits) / top_k,
        "mrr": 1 / first_rank if first_rank is not None else 0.0,
        "ndcg": dcg / ideal_dcg if ideal_dcg else 0.0,
        "hits": len(hits),
        "relevant_total": len(grades),
    }


def percentile_95(values: Sequence[float]) -> float:
    """Return the nearest-rank 95th percentile, or zero for no samples."""

    return sorted(values)[math.ceil(len(values) * 0.95) - 1] if values else 0.0
