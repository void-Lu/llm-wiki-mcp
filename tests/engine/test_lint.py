from __future__ import annotations

from itertools import combinations
from pathlib import Path

from engine.lint import _bands, lint_vault


def _page(root: Path, name: str, metadata: str, body: str) -> None:
    path = root / "wiki" / "global" / f"{name}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\n{metadata}\n---\n\n{body}\n", encoding="utf-8")


def test_five_simhash_bands_recall_every_pair_with_hamming_distance_at_most_four() -> None:
    base = 0
    bands = _bands(base)
    for bits in combinations(range(64), 4):
        candidate = sum(1 << bit for bit in bits)
        assert any(left == right for left, right in zip(bands, _bands(candidate), strict=True))


def test_lint_reports_fact_and_relation_conflicts_and_broken_links(tmp_path: Path) -> None:
    _page(tmp_path, "alpha", 'id: P-001\ncontradicts: [P-002]\nsupersedes: [P-999]',
          '[[missing-page]]\n\n## Facts\n<!-- fact:M-001 {"entity":"engine","fact_key":"rotation","value":"clockwise"} -->')
    _page(tmp_path, "beta", 'id: P-002\nsuperseded_by: P-998',
          'Distinct evidence.\n\n## Facts\n<!-- fact:M-002 {"entity":"engine","fact_key":"rotation","value":"counterclockwise"} -->')

    report = lint_vault(tmp_path)
    assert report["ok"] is True
    assert len(report["fact_conflicts"]) == 1
    assert report["contradiction_edges"] == [{"pages": ["wiki/global/alpha.md", "wiki/global/beta.md"]}]
    assert report["broken_wikilinks"] == [{"path": "wiki/global/alpha.md", "target": "missing-page"}]
    assert report["orphaned_superseded_by"] == [
        {"path": "wiki/global/alpha.md", "target": "P-999"},
        {"path": "wiki/global/beta.md", "target": "P-998"},
    ]
    assert set(lint_vault(tmp_path, contradictions=True)) - {"path_scope"} == {
        "ok", "fact_conflicts", "contradiction_edges",
    }
    assert not (tmp_path / ".llm-wiki").exists()


def test_lint_detects_identical_pages_as_near_duplicates(tmp_path: Path) -> None:
    _page(tmp_path, "one", 'id: P-101', "The same stable statement is present here.")
    _page(tmp_path, "two", 'id: P-102', "The same stable statement is present here.")
    assert lint_vault(tmp_path)["near_duplicates"] == [{"pages": ["wiki/global/one.md", "wiki/global/two.md"]}]


def test_lint_checks_orphans_on_retired_and_superseded_pages_and_resolves_targets(tmp_path: Path) -> None:
    _page(tmp_path, "new", "id: P-010", "Current knowledge.")
    _page(tmp_path, "old", "id: P-011\nstatus: superseded\nsuperseded_by: P-010", "Old knowledge.")
    _page(tmp_path, "by-path", "id: P-012\nstatus: resolved\nsuperseded_by: wiki/global/new.md", "Resolved note.")
    _page(tmp_path, "by-link", "id: P-013\nstatus: accepted\nsuperseded_by: '[[new]]'", "Accepted note.")
    _page(tmp_path, "retired", "id: P-014\nstatus: deprecated\nsuperseded_by: '[[missing]]'", "Retired note.")
    _page(tmp_path, "target", "id: P-020\nstatus: superseded\nsuperseded_by: P-999", "Old target.")
    _page(tmp_path, "replacement", "id: P-021\nstatus: accepted\nsupersedes: [P-020]", "Replacement.")

    report = lint_vault(tmp_path)

    assert report["orphaned_superseded_by"] == [
        {"path": "wiki/global/retired.md", "target": "[[missing]]"},
        {"path": "wiki/global/target.md", "target": "P-999"},
    ]
    assert not (tmp_path / ".llm-wiki").exists()


def test_lint_ignores_fact_only_simhash_and_keeps_accepted_history(tmp_path: Path) -> None:
    _page(tmp_path, "fact-one", "id: P-101", '## Facts\n<!-- fact:M-101 {"entity":"x","fact_key":"a","value":"one"} -->')
    _page(tmp_path, "fact-two", "id: P-102", '## Facts\n<!-- fact:M-102 {"entity":"x","fact_key":"b","value":"two"} -->')
    _page(tmp_path, "accepted", "id: P-103\nstatus: accepted", "Same historical statement.")
    _page(tmp_path, "resolved", "id: P-104\nstatus: resolved", "Same historical statement.")
    _page(tmp_path, "superseded", "id: P-105\nstatus: superseded", "Same historical statement.")
    _page(tmp_path, "deprecated", "id: P-106\nstatus: deprecated", "Same historical statement.")

    report = lint_vault(tmp_path)

    assert report["near_duplicates"] == [{"pages": ["wiki/global/accepted.md", "wiki/global/resolved.md"]}]


def test_lint_repair_plan_is_deterministic_and_read_only(tmp_path: Path) -> None:
    _page(tmp_path, "source", "id: P-201\nsuperseded_by: P-999", "[[MISSING]]\n\nDistinct source.")
    _page(tmp_path, "one", "id: P-202", "Shared stable text for duplicate detection.")
    _page(tmp_path, "two", "id: P-203", "Shared stable text for duplicate detection.")
    nested = tmp_path / "wiki/concepts/domain"
    nested.mkdir(parents=True)
    (nested / "missing-target.md").write_text("---\ntitle: Missing\n---\n\n# Missing\n\nTarget page.", encoding="utf-8")

    report = lint_vault(tmp_path, emit_repair_plan=True)

    assert {item["kind"] for item in report["repair_plan"]} >= {
        "broken_wikilink", "near_duplicate", "orphaned_superseded_by", "layout_convergence",
    }
    assert any(item["kind"] == "layout_convergence" and "wiki/concepts/" in item["recommendation"]
               for item in report["repair_plan"])
    assert not any(item["kind"] == "nested_concept_page" for item in report["layout_warnings"])
    assert not (tmp_path / ".llm-wiki").exists()
