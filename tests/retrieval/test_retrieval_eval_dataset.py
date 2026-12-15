"""评测数据集 schema owner 的无 vault 纯函数测试。"""

from __future__ import annotations

import pytest

from retrieval.retrieval_eval_dataset import (
    EvaluationFilterContract,
    RetrievalEvalError,
    normalize_evaluation_filter_contract,
    parse_evaluation_case,
    parse_evaluation_manifest,
)


def test_dataset_schema_parser_builds_case_without_vault() -> None:
    manifest = parse_evaluation_manifest(
        {
            "schema_version": 1,
            "dataset_id": "unit",
            "revision": "rev-1",
            "abstention_threshold": 0.5,
        }
    )
    case = parse_evaluation_case(
        {
            "schema_version": 1,
            "id": "invoice",
            "query": "invoice approval",
            "relevant": [{"path": "wiki/concepts/invoice.md", "grade": 3}],
            "filters": {"type": "concept", "tags": ["finance"]},
            "answerable": True,
            "language": "en",
            "tags": ["smoke"],
            "notes": "pure parser",
        },
        1,
    )

    assert manifest.dataset_id == "unit"
    assert case.relevant[0].path == "wiki/concepts/invoice.md"
    assert case.filters == {"filter_type": "concept", "filter_tags": ["finance"]}


def test_dataset_filter_owner_rejects_conflicting_aliases() -> None:
    contract = normalize_evaluation_filter_contract(
        {"project": "Alpha", "filter_tags": ["finance"], "pathPrefix": "wiki/concepts/"},
        "aliases",
    )
    assert isinstance(contract, EvaluationFilterContract)
    assert dict(contract.public) == {"tags": ["finance"], "path_prefix": "wiki/concepts/"}
    assert dict(contract.matcher) == {
        "tags": ("finance",),
        "path_prefix": "wiki/concepts/",
        "project": "Alpha",
    }

    with pytest.raises(RetrievalEvalError, match="type and filter_type disagree"):
        normalize_evaluation_filter_contract({"type": "concept", "filter_type": "entity"}, "conflict")


def test_dataset_case_accepts_one_to_three_query_variants() -> None:
    case = parse_evaluation_case(
        {
            "schema_version": 1,
            "id": "multilingual",
            "query": ["Orchid turbine", "兰花涡轮", "rotor direction"],
            "relevant": [{"path": "wiki/concepts/turbine.md", "grade": 3}],
            "answerable": True,
            "language": "mixed",
        },
        1,
    )
    assert case.query == ("Orchid turbine", "兰花涡轮", "rotor direction")

    for invalid in ([], ["one", "two", "three", "four"], ["one", " "]):
        with pytest.raises(RetrievalEvalError, match="query must be"):
            parse_evaluation_case({
                "schema_version": 1, "id": "invalid", "query": invalid,
                "relevant": [{"path": "wiki/concepts/turbine.md", "grade": 3}],
                "answerable": True, "language": "en",
            }, 1)


def test_schema_v2_rejects_wrapper_only_and_near_identical_variants_including_negatives() -> None:
    from copy import deepcopy

    base = {
        "schema_version": 2, "id": "variant", "query": [
            "Please find the warranty period", "Could you show the warranty period",
        ], "relevant": [], "answerable": False, "language": "en",
    }
    with pytest.raises(RetrievalEvalError, match="request wrapper or template"):
        parse_evaluation_case(base, 1)
    chinese_wrapper = {**base, "query": ["请查询保修期限", "帮我查找保修期限"]}
    with pytest.raises(RetrievalEvalError, match="request wrapper or template"):
        parse_evaluation_case(chinese_wrapper, 1)

    near_identical = deepcopy(base)
    near_identical["query"] = ["orchid turbine vibration frequency report", "orchid turbine vibration frequency reports"]
    with pytest.raises(RetrievalEvalError, match="near-identical shells"):
        parse_evaluation_case(near_identical, 1)


def test_schema_v2_requires_two_or_three_real_query_variants() -> None:
    base = {
        "schema_version": 2, "id": "variant-count", "query": "How does the handler work?",
        "relevant": [], "answerable": False, "language": "en",
    }
    with pytest.raises(RetrievalEvalError, match="2 or 3 distinct query variants"):
        parse_evaluation_case(base, 1)
    for query in (["one query"], ["same query", "same query"], ["one query", "two query", "three query", "four query"]):
        with pytest.raises(RetrievalEvalError):
            parse_evaluation_case({**base, "query": query}, 1)


@pytest.mark.parametrize(
    ("queries", "tags", "relevant"),
    [
        (["What caused the turbine to stop?", "转子为何停止旋转？"], [], []),
        (["What changed in API_TOKEN?", "Explain API_TOKEN behavior"], [], []),
        (["Project Atlas sequence stage one result", "Project Atlas sequence stage two result"],
         ["multi_hop_1hop"], [{"path": "wiki/a.md", "grade": 3}, {"path": "wiki/b.md", "grade": 2}]),
        (["Why did the turbine stop?", "What caused the rotor to cease rotating?"], [], []),
    ],
)
def test_schema_v2_accepts_authentic_variant_classes(
    queries: list[str], tags: list[str], relevant: list[dict[str, object]],
) -> None:
    case = parse_evaluation_case({
        "schema_version": 2, "id": "authentic", "query": queries, "relevant": relevant,
        "answerable": bool(relevant), "language": "mixed", "tags": tags,
    }, 1)
    assert case.query == tuple(queries)


def test_dataset_schema_parser_rejects_invalid_answerability_and_grade() -> None:
    base = {
        "schema_version": 1,
        "id": "case",
        "query": "query",
        "relevant": [{"path": "wiki/concepts/a.md", "grade": 3}],
        "answerable": False,
        "language": "en",
    }
    with pytest.raises(RetrievalEvalError) as no_answer_error:
        parse_evaluation_case(base, 1)
    assert no_answer_error.value.code == "invalid_no_answer_case"

    invalid_grade = {**base, "answerable": True, "relevant": [{"path": "wiki/concepts/a.md", "grade": 4}]}
    with pytest.raises(RetrievalEvalError) as grade_error:
        parse_evaluation_case(invalid_grade, 1)
    assert grade_error.value.code == "invalid_grade"


def test_case_accepts_forbidden_paths_and_identifiers() -> None:
    raw = {
        "schema_version": 1, "id": "forbidden", "query": "current behavior", "relevant": [],
        "answerable": False, "language": "en", "forbidden_ids": ["p-1", "M-123"],
        "forbidden_paths": ["wiki/archive/old.md"],
    }
    case = parse_evaluation_case(raw, 1)
    assert case.forbidden == ("P-1", "M-123", "wiki/archive/old.md")


@pytest.mark.parametrize("value", ["../outside.md", "", 3])
def test_case_rejects_invalid_forbidden_targets(value: object) -> None:
    raw = {
        "schema_version": 2, "id": "invalid-forbidden", "query": "current behavior", "relevant": [],
        "answerable": False, "language": "en", "forbidden": [value],
    }
    with pytest.raises(RetrievalEvalError):
        parse_evaluation_case(raw, 1)
