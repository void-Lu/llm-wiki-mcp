from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest
from mcp.types import CallToolResult, TextContent

from app.cli import _parser, _review_artifacts, main
from common.privacy import io_path
from engine.files import EngineError
from engine.raw_sync import sync
from engine.store import Store
from eval.bench import (
    _arguments, _compact_entries, _compact_targets, _diagnostics, _raw_promotion_transition, _stats,
    _superseded_paths,
)


REPO = Path(__file__).resolve().parents[2]
GRAPH_FIXTURE = REPO / "tests" / "fixtures" / "retrieval" / "graph_v1"
V21_FIXTURE = REPO / "tests" / "fixtures" / "retrieval" / "v21_zero_vector"
V22_FIXTURE = REPO / "tests" / "fixtures" / "retrieval" / "v22_cn_en_mixed"
V24_SUPERSEDE_FIXTURE = REPO / "tests" / "fixtures" / "retrieval" / "v24_supersede_trap"
V24_CONTRADICTION_FIXTURE = REPO / "tests" / "fixtures" / "retrieval" / "v24_contradiction_pair"


def test_cli_exposes_v2_commands() -> None:
    assert _parser().parse_args(["eval", "--root", "C:/vault", "--dataset", "cases.jsonl"]).command == "eval"
    assert _parser().parse_args(["lint", "--contradictions", "--root", "C:/vault"]).command == "lint"
    assert _parser().parse_args(["lint", "--emit-repair-plan", "--out", "report.json", "--root", "C:/vault"]).emit_repair_plan
    assert _parser().parse_args(["server"]).command == "server"
    assert _parser().parse_args([
        "eval", "--root", "C:/vault", "--dataset", "cases.jsonl", "--raw-fallback",
    ]).raw_fallback
    assert _parser().parse_args([
        "eval", "--root", "C:/vault", "--dataset", "cases.jsonl", "--diagnostics",
    ]).diagnostics
    with pytest.raises(SystemExit):
        _parser().parse_args(["server", "--profile", "core"])
    with pytest.raises(SystemExit):
        _parser().parse_args(["bench", "--profile", "ci", "--output-dir", "reports"])


def test_raw_sync_profiles_are_manifest_and_markdown() -> None:
    parser = _parser()
    base = ["raw", "sync", "--root", "C:/vault", "--source", "C:/docs", "--target", "raw/sources/file/docs"]
    assert parser.parse_args([*base, "--profile", "manifest"]).profile == "manifest"
    assert parser.parse_args([*base, "--profile", "markdown"]).profile == "markdown"
    assert parser.parse_args(base).profile is None
    assert parser.parse_args([*base, "--ignore-archive-references"]).ignore_archive_references
    with pytest.raises(SystemExit):
        parser.parse_args([*base, "--profile", "net" + "suite-help"])
    assert parser.parse_args(["raw", "verify", "--root", "C:/vault"]).action == "verify"
    assert parser.parse_args(["spec", "export", "--root", "C:/vault", "--out", "C:/out"]).command == "spec"


def test_cli_rebind_and_export_outputs_must_be_outside_vault(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    vault, source = tmp_path / "vault", tmp_path / "source"
    vault.mkdir()
    source.mkdir()
    rebind = vault / "review.json"
    rebind.write_text("[]", encoding="utf-8")
    code = main(["raw", "sync", "--root", str(vault), "--source", str(source), "--target",
                 "raw/sources/file/docs", "--rebind", str(rebind)])
    assert code == 2 and json.loads(capsys.readouterr().out)["code"] == "invalid_output_path"

    code = main(["spec", "export", "--root", str(vault), "--out", str(vault / "export")])
    assert code == 2 and json.loads(capsys.readouterr().out)["code"] == "invalid_output_path"

    link = tmp_path / "review-link.json"
    try:
        link.symlink_to(rebind)
    except OSError:
        pytest.skip("symlink creation is unavailable")
    code = main(["raw", "sync", "--root", str(vault), "--source", str(source), "--target",
                 "raw/sources/file/docs", "--rebind", str(link)])
    assert code == 2 and json.loads(capsys.readouterr().out)["code"] == "invalid_output_path"


def test_restore_rebind_conflict_is_rejected_before_vault_access(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code = main(["raw", "sync", "--root", str(tmp_path / "missing-vault"), "--restore", "op",
                 "--target", "raw/sources/file/docs", "--rebind", str(tmp_path / "missing.json")])
    result = json.loads(capsys.readouterr().out)
    assert code == 2 and result["code"] == "invalid_command"


@pytest.mark.parametrize("flag", ["--check-archive-references", "--ignore-archive-references"])
def test_restore_archive_reference_flags_are_rejected_before_vault_access(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], flag: str,
) -> None:
    code = main(["raw", "sync", "--root", str(tmp_path / "missing-vault"), "--restore", "op",
                 "--target", "raw/sources/file/docs", flag])
    assert code == 2 and json.loads(capsys.readouterr().out)["code"] == "invalid_command"


@pytest.mark.parametrize("flag", ["--emit-rebind-suggestions", "--emit-review-list"])
def test_rebind_artifact_outputs_inside_vault_are_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], flag: str,
) -> None:
    root, source = tmp_path / "vault", tmp_path / "source"
    root.mkdir()
    source.mkdir()
    output = root / "artifact.json"
    code = main(["raw", "sync", "--root", str(root), "--source", str(source), "--target",
                 "raw/sources/file/docs", "--dry-run", flag, str(output)])
    assert code == 2 and json.loads(capsys.readouterr().out)["code"] == "invalid_output_path"
    assert not output.exists()


def test_spec_export_requires_absolute_cli_output_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    monkeypatch.chdir(tmp_path)
    code = main(["spec", "export", "--root", str(root), "--out", "relative-export"])
    assert code == 2 and json.loads(capsys.readouterr().out)["code"] == "invalid_output_path"
    assert not (tmp_path / "relative-export").exists()


def test_cli_archive_reference_modes_and_restore_conflicts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    root, source = tmp_path / "vault", tmp_path / "source"
    root.mkdir()
    source.mkdir()
    target = "raw/sources/file/docs"
    io_path(source / "a.md").write_bytes(b"# initial\n")
    store = Store(root)
    preview = sync(store, target=target, source=source)
    assert sync(store, target=target, source=source, apply=preview["plan_hash"])["ok"]
    page = root / "wiki/global/history.md"
    page.parent.mkdir(parents=True)
    page.write_text(f"---\nsources: [{target}/a.md]\n---\n# History\n", encoding="utf-8")
    archive_plan = store.execute([{"op": "archive", "paths": ["wiki/global/history.md"], "reason": "deprecated"}])
    assert store.execute(confirm_plan_id=archive_plan["plan_id"])["ok"]
    io_path(source / "a.md").write_bytes(b"# updated\n")
    args = ["raw", "sync", "--root", str(root), "--source", str(source), "--target", target]

    assert main([*args, "--check-archive-references"]) == 2
    strict = json.loads(capsys.readouterr().out)
    assert strict["code"] == "mirror_conflict"

    assert main([*args, "--ignore-archive-references"]) == 0
    skipped = json.loads(capsys.readouterr().out)
    assert skipped["archive_references_skipped"] is True
    assert skipped["status"] == "preview"


def test_raw_sync_progress_reports_counts_and_elapsed_only_on_stderr(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    root, source = tmp_path / "vault", tmp_path / "source"
    root.mkdir()
    source.mkdir()
    io_path(source / "a.md").write_bytes(b"# page\n")

    code = main(["raw", "sync", "--root", str(root), "--source", str(source),
                 "--target", "raw/sources/file/docs"])
    captured = capsys.readouterr()

    assert code == 0 and json.loads(captured.out)["status"] == "preview"
    assert captured.err.splitlines()[0].startswith("raw sync: planning files=0 changes=0 elapsed=")
    assert "raw sync: planned files=1 changes=1 elapsed=" in captured.err


def test_cli_does_not_write_empty_review_artifact_for_non_conflict_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    root, source = tmp_path / "vault", tmp_path / "source"
    root.mkdir()
    source.mkdir()
    target = "raw/sources/file/docs"
    io_path(source / "a.md").write_bytes(b"# initial\n")
    store = Store(root)
    preview = sync(store, target=target, source=source)
    assert sync(store, target=target, source=source, apply=preview["plan_hash"])["ok"]
    io_path(root / target / "a.md").write_bytes(b"external drift\n")
    output = tmp_path / "suggestions.json"

    code = main(["raw", "sync", "--root", str(root), "--source", str(source), "--target", target,
                 "--dry-run", "--emit-rebind-suggestions", str(output)])

    assert code == 2 and json.loads(capsys.readouterr().out)["code"] == "mirror_drift"
    assert not output.exists()


def test_raw_verify_rejects_noncanonical_target_and_reports_drift(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    root, source = tmp_path / "vault", tmp_path / "source"
    root.mkdir()
    source.mkdir()
    target = "raw/sources/file/docs"
    io_path(source / "a.md").write_bytes(b"# indexed\n")
    store = Store(root)
    preview = sync(store, target=target, source=source)
    assert sync(store, target=target, source=source, apply=preview["plan_hash"])["ok"]

    code = main(["raw", "verify", "--root", str(root), "--target", "raw/sources/../wiki"])
    assert code == 2 and json.loads(capsys.readouterr().out)["code"] == "invalid_mirror"

    io_path(root / target / "a.md").write_bytes(b"changed on disk\n")
    code = main(["raw", "verify", "--root", str(root)])
    result = json.loads(capsys.readouterr().out)
    assert code == 2 and result["ok"] is False
    assert result["changed_indexed_paths"] == [f"{target}/a.md"]
    assert result["mirrors"][0]["drift"] == ["a.md"]


def test_archive_verify_reports_missing_raw_dependencies(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    page = root / "wiki/global/history.md"
    page.parent.mkdir(parents=True)
    dependency = "raw/sources/file/docs/missing.md"
    page.write_text(f"---\nsources: [{dependency}]\n---\n# History\n", encoding="utf-8")
    store = Store(root)
    archive_plan = store.execute([{"op": "archive", "paths": ["wiki/global/history.md"], "reason": "deprecated"}])
    assert store.execute(confirm_plan_id=archive_plan["plan_id"])["ok"]

    code = main(["archive", "verify", "--root", str(root)])
    result = json.loads(capsys.readouterr().out)
    assert code == 0 and result["missing_raw_dependencies"] == [dependency]


def test_doctor_runs_without_vault_and_keeps_executable_field(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("LLM_WIKI_CONFIG_DIR", str(tmp_path / "no-config"))
    assert main(["doctor"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["ok"] is True
    assert result["executable"] == sys.executable


def test_review_artifacts_deduplicate_and_mark_unsupported_rebindings() -> None:
    report = {
        "changes": [
            {"path": "a.md", "change_kind": "body_changed"},
            {"path": "b.md", "change_kind": "body_changed"},
            {"path": "c.md", "change_kind": "body_changed"},
            {"path": "d.md", "change_kind": "body_changed"},
        ],
        "conflicts": [
            {"page": "wiki/global/page.md", "path": "a.md", "reason": "referenced"},
            {"page": "wiki/global/page.md", "path": "a.md", "reason": "referenced"},
            {"page": "wiki/global/fact.md", "path": "b.md", "reason": "referenced", "short_id": "M-001"},
            {"page": "wiki/global/locked.md", "path": "c.md", "reason": "referenced", "locked_fields": True},
            {"page": "wiki/entities/shared-specs/general/specs/common/rule.md", "path": "d.md",
             "reason": "referenced"},
        ],
    }
    suggestions, review = _review_artifacts(report)
    rows = review["body_changed"]

    assert suggestions == [{"page": "wiki/global/page.md", "path": "a.md", "to": "a.md"}]
    assert len(rows) == 4
    assert next(row for row in rows if row["page"].endswith("fact.md"))["blocked_by"] == ["short_id"]
    assert next(row for row in rows if row["page"].endswith("locked.md"))["blocked_by"] == ["locked_fields"]
    assert next(row for row in rows if row["page"].endswith("rule.md"))["blocked_by"] == ["spec_path"]


def test_read_only_verify_and_doctor_cli_keep_stdout_json(tmp_path: Path, capfd: pytest.CaptureFixture[str]) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    assert main(["index", "build", "--root", str(root), "--scope", "all"]) == 0
    output = capfd.readouterr()
    assert json.loads(output.out)["ok"] is True
    assert "index build: started scopes=3" in output.err and "index: complete scopes=3 pages=0 elapsed=" in output.err

    def snapshot() -> dict[str, bytes]:
        return {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*") if path.is_file()}

    before = snapshot()
    assert main(["raw", "verify", "--root", str(root)]) == 0
    raw_result = capfd.readouterr()
    assert json.loads(raw_result.out)["ok"] is True and raw_result.err == ""
    assert main(["verify", "--root", str(root)]) == 0
    verify_result = capfd.readouterr()
    assert json.loads(verify_result.out)["ok"] is True and verify_result.err == ""
    assert snapshot() == before

    assert main(["doctor", "--root", str(root)]) == 0
    doctor = json.loads(capfd.readouterr().out)
    assert doctor.get("version_drift_warning") is None
    assert "raw_verify" in doctor["capabilities"]


def test_raw_sync_cli_errors_use_public_contract(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root, source = tmp_path / "vault", tmp_path / "empty-source"
    root.mkdir()
    source.mkdir()
    code = main([
        "raw", "sync", "--root", str(root), "--source", str(source),
        "--target", "raw/sources/file/example",
    ])
    result = json.loads(capsys.readouterr().out)
    assert code == 2 and result["code"] == "incomplete_snapshot"
    assert result["message"] and isinstance(result["retryable"], bool)
    assert result["correlation_id"] and result["status"] == "blocked"


def test_eval_arguments_make_raw_scope_explicit() -> None:
    from retrieval.retrieval_eval_dataset import load_retrieval_dataset

    case = load_retrieval_dataset(GRAPH_FIXTURE / "cases.jsonl").cases[0]

    assert _arguments(case, False, True)[1]["raw_fallback"] is False
    assert _arguments(case, False, True, raw_fallback=True)[1]["raw_fallback"] is True


def test_compact_eval_reads_visible_locators_and_checks_row_count() -> None:
    body = ("[M-002|P-001|fact] 订单.limit: 10\n(src: 文档)\n[CONFLICT: M-003]\n"
            "[P-002|fact] wiki/global/说明.md: text\nraw/file.txt: snippet")

    def response(count: int) -> CallToolResult:
        return CallToolResult(content=[TextContent(type="text", text=f"STATUS: OK ({count} hits, {len(body.encode())}B)\n{body}")])

    assert _compact_targets(response(3)) == ["M-002", "wiki/global/说明.md", "raw/file.txt"]
    assert _compact_entries(response(3))[0]["conflict_marker"] is True
    assert _compact_entries(response(3))[1]["conflict_marker"] is False
    with pytest.raises(EngineError):
        _compact_targets(response(2))


def test_raw_promotion_hint_repeat_can_only_truncate_raw_results() -> None:
    assert _raw_promotion_transition(
        ["raw/a.md", "raw/b.md"], ["raw/a.md"], "raw", "raw", False, True,
    )
    assert not _raw_promotion_transition(
        ["wiki/a.md", "wiki/b.md"], ["wiki/a.md"], "active", "active", False, True,
    )
    assert not _raw_promotion_transition(
        ["raw/a.md"], ["raw/b.md"], "raw", "raw", False, True,
    )


def test_forbidden_false_recall_uses_declared_target_count() -> None:
    def row(case_id: str, *, hits: list[str], forbidden_count: int) -> dict[str, object]:
        return {
            "id": case_id, "answerable": False, "latency_ms": [1.0], "ranking": {
                str(k): {"recall": None, "mrr": None, "ndcg": None} for k in (1, 3, 5, 10)
            }, "filters_ok": True, "ranked_paths": [], "superseded_hits": 0, "retrieved_count": 0,
            "forbidden_hits": hits, "forbidden_count": forbidden_count, "contradicts_paired": None,
            "tier_order_ok": None, "abstained": True, "ok": True, "budget_ok": True, "tags": [],
        }

    metrics = _stats([row("one", hits=["P-1"], forbidden_count=2), row("two", hits=[], forbidden_count=1)])
    assert metrics["forbidden_false_recall_rate"] == pytest.approx(1 / 3)


def test_diagnostics_have_stable_case_ids_and_aggregate_evidence() -> None:
    rows = [
        {"id": "negative-b", "answerable": False, "ranked_paths": ["wiki/a.md", "wiki/b.md"],
         "retrieved_count": 2, "latency_ms": [8.0, 10.0]},
        {"id": "positive-a", "answerable": True, "relevant_paths": ["wiki/a.md", "wiki/c.md"],
         "ranked_paths": ["wiki/a.md"], "retrieved_count": 1, "latency_ms": [30.0, 20.0],
         "ranking": {"5": {"recall": 0.5}}},
    ]

    diagnostics = _diagnostics(rows)

    assert diagnostics["false_positives"]["retrieved_hit_count"] == 2
    assert diagnostics["false_positives"]["top"][0]["id"] == "negative-b"
    assert diagnostics["missed_positives"]["missing_relevant_count"] == 1
    assert diagnostics["missed_positives"]["top"][0]["id"] == "positive-a"
    assert [case["id"] for case in diagnostics["slowest"]["top"]] == ["positive-a", "negative-b"]


def test_superseded_paths_include_status_links_and_transitive_ancestors(tmp_path: Path) -> None:
    pages = {
        "current.md": '---\nid: P-1\nsupersedes: ["[[middle]]"]\n---\n# Current\n',
        "middle.md": '---\nid: P-2\nsupersedes: ["[[old]]"]\n---\n# Middle\n',
        "old.md": "---\nid: P-3\n---\n# Old\n",
        "deprecated.md": "---\nid: P-4\nstatus: deprecated\n---\n# Deprecated\n",
        "explicit.md": "---\nid: P-5\nsuperseded_by: current\n---\n# Explicit\n",
    }
    wiki = tmp_path / "wiki" / "global"
    wiki.mkdir(parents=True)
    for name, content in pages.items():
        (wiki / name).write_text(content, encoding="utf-8")

    assert _superseded_paths(tmp_path) == {
        "wiki/global/middle.md", "wiki/global/old.md", "wiki/global/deprecated.md", "wiki/global/explicit.md",
    }


def test_lint_repair_plan_writes_outside_vault_and_rejects_inside(tmp_path: Path, capfd: pytest.CaptureFixture[str]) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    report = tmp_path / "repair.json"
    assert main(["lint", "--root", str(vault), "--emit-repair-plan", "--out", str(report)]) == 0
    capfd.readouterr()
    assert json.loads(report.read_text(encoding="utf-8"))["repair_plan"] == []

    inside = vault / "repair.json"
    assert main(["lint", "--root", str(vault), "--emit-repair-plan", "--out", str(inside)]) == 2
    assert json.loads(capfd.readouterr().out)["code"] == "invalid_output_path"
    assert not inside.exists()


@pytest.mark.slow
def test_eval_cli_builds_report_from_an_isolated_vault_copy(tmp_path: Path, capfd: pytest.CaptureFixture[str]) -> None:
    vault = tmp_path / "vault"
    shutil.copytree(GRAPH_FIXTURE / "vault", vault)
    reports = tmp_path / "reports"

    assert main(["index", "build", "--root", str(vault), "--scope", "all"]) == 0
    capfd.readouterr()
    assert main([
        "eval", "--root", str(vault), "--dataset", str(GRAPH_FIXTURE / "cases.jsonl"),
        "--manifest", str(GRAPH_FIXTURE / "cases.manifest.json"), "--output-dir", str(reports), "--repeats", "2",
        "--measurement", "stdio-warm-steady-state", "--diagnostics",
    ]) == 0

    report = json.loads(capfd.readouterr().out)
    assert report["ok"] is True
    assert report["candidate"]["measurement"] == "stdio-warm-steady-state-v1"
    assert report["compact"]["measurement"] == report["candidate"]["measurement"]
    assert report["compact"]["budget"]["limit"] == 1800
    assert report["candidate"]["budget"]["limit"] == 2600
    assert report["compact"]["readback"]["failed"] == 0
    assert report["compact"]["metrics"]["budget_violations"] == 0
    assert report["candidate"]["diagnostics"]["slowest"]["top"]
    assert report["compact"]["diagnostics"]["false_positives"]["top"] == []
    assert "compact/1800" in (reports / "eval.md").read_text(encoding="utf-8")
    assert "Diagnostics" in (reports / "eval.md").read_text(encoding="utf-8")
    assert (reports / "eval.json").is_file()
    assert (reports / "eval.md").is_file()


def test_v21_eval_reports_multilingual_and_quality_metrics(tmp_path: Path, capfd: pytest.CaptureFixture[str]) -> None:
    vault = tmp_path / "vault"
    shutil.copytree(V21_FIXTURE / "vault", vault)
    assert main(["index", "build", "--root", str(vault), "--scope", "all"]) == 0
    capfd.readouterr()

    assert main([
        "eval", "--root", str(vault), "--dataset", str(V21_FIXTURE / "cases.jsonl"),
        "--manifest", str(V21_FIXTURE / "cases.manifest.json"), "--repeats", "2",
    ]) == 0
    report = json.loads(capfd.readouterr().out)
    metrics = report["candidate"]["metrics"]
    assert report["compact"]["metrics"]["ranking"]["3"]["recall"] == 1
    assert report["compact"]["metrics"]["false_positive_rate"] == 0
    assert metrics["ranking"]["3"]["recall"] == 1
    assert metrics["false_positive_rate"] == 0
    assert metrics["superseded_false_recall_rate"] == 0
    assert metrics["contradicts_paired_rate"] == 1
    assert metrics["tier_order_ok"] == 1
    assert report["gate"]["status"] == "unproven"


@pytest.mark.slow
@pytest.mark.parametrize(
    ("fixture", "quality_metrics"),
    [
        (V24_SUPERSEDE_FIXTURE, ("forbidden_false_recall_rate", "superseded_false_recall_rate")),
        (V24_CONTRADICTION_FIXTURE, ("forbidden_false_recall_rate", "contradicts_paired_rate")),
    ],
)
def test_v24_eval_fixtures_enforce_forbidden_and_conflict_gates(
    fixture: Path, quality_metrics: tuple[str, ...], tmp_path: Path, capfd: pytest.CaptureFixture[str],
) -> None:
    vault = tmp_path / "vault"
    shutil.copytree(fixture / "vault", vault, ignore=shutil.ignore_patterns(".llm-wiki"))
    reports = tmp_path / "reports"

    assert main(["index", "build", "--root", str(vault), "--scope", "active"]) == 0
    capfd.readouterr()
    assert main([
        "eval", "--root", str(vault), "--dataset", str(fixture / "cases.jsonl"),
        "--manifest", str(fixture / "cases.manifest.json"), "--output-dir", str(reports), "--repeats", "2",
    ]) == 0
    report = json.loads(capfd.readouterr().out)
    for section in ("candidate", "compact"):
        for metric in quality_metrics:
            assert report[section]["metrics"][metric] == (1 if metric == "contradicts_paired_rate" else 0)


def test_eval_tune_runs_read_only_local_grid(tmp_path: Path, capfd: pytest.CaptureFixture[str]) -> None:
    vault = tmp_path / "vault"
    shutil.copytree(V22_FIXTURE / "vault", vault)
    assert main(["index", "build", "--root", str(vault), "--scope", "all"]) == 0
    capfd.readouterr()

    assert main([
        "eval", "--root", str(vault), "--dataset", str(V22_FIXTURE / "cases.jsonl"),
        "--manifest", str(V22_FIXTURE / "cases.manifest.json"), "--tune",
    ]) == 0

    report = json.loads(capfd.readouterr().out)
    assert report["mode"] == "tune"
    assert report["evaluated"] == 24
    assert report["zero_writes"] is True
    assert set(report["best"]["recall_at_1_3_5"]) == {"1", "3", "5"}
