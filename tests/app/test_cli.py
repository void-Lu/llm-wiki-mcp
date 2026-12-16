from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp.types import CallToolResult, TextContent

import app.cli as cli
from app.cli import _parser, main
from engine.files import EngineError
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
    with pytest.raises(SystemExit):
        parser.parse_args([*base, "--profile", "net" + "suite-help"])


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


def test_cli_verifies_vault_and_exports_spec(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from engine.index import IndexStore

    root = tmp_path / "vault"
    source = root / "wiki/entities/shared-specs/team/specs/reference.md"
    source.parent.mkdir(parents=True)
    source.write_text("# Reference\n", encoding="utf-8")
    IndexStore(root).rebuild()

    assert main(["doctor", "--root", str(root)]) == 0
    doctor = json.loads(capsys.readouterr().out)
    assert "spec_export" in doctor["capabilities"]
    assert doctor["executable"] == sys.executable
    assert main(["verify", "--root", str(root)]) == 0
    assert json.loads(capsys.readouterr().out)["raw"]["ok"]

    args = ["spec", "export", "--root", str(root)]
    destination = tmp_path / "output"
    assert main([*args, "--out", str(destination)]) == 0
    assert (destination / "team/specs/reference.md").read_bytes() == source.read_bytes()
    assert json.loads(capsys.readouterr().out)["ok"]
    assert main([*args, "--out", str(root / "output")]) != 0
    assert not (root / "output").exists()
    assert json.loads(capsys.readouterr().out)["code"] == "invalid_output_path"
    with pytest.raises(SystemExit) as version:
        main(["--version"])
    assert version.value.code == 0
    assert capsys.readouterr().out.startswith("2.5.2")


def test_doctor_handles_invalid_source_version_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli.tomllib, "loads", lambda _text: {})

    doctor = cli._doctor()

    assert doctor["ok"] is True
    assert doctor["version_drift_warning"]["message"] == "Source project version metadata could not be read."


def test_verify_preserves_recovery_pending_error_code(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from engine.index import IndexStore

    root = tmp_path / "vault"
    IndexStore(root).rebuild("raw")
    pending = root / ".llm-wiki" / "pending-commit.json"
    pending.write_text('{"affected_scopes": ["raw"]}', encoding="utf-8")

    assert main(["verify", "--root", str(root)]) == 2
    assert json.loads(capsys.readouterr().out)["code"] == "recovery_pending"


def test_verify_reuses_archive_pending_and_missing_dependency_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from engine.index import IndexStore

    root = tmp_path / "vault"
    IndexStore(root).rebuild("archive")
    pending = root / ".llm-wiki" / "pending-commit.json"
    pending.write_text('{"affected_scopes": ["archive"]}', encoding="utf-8")

    assert main(["verify", "--root", str(root)]) == 2
    assert json.loads(capsys.readouterr().out)["code"] == "recovery_pending"

    pending.unlink()
    manifest = SimpleNamespace(archive_id="A-1", dependencies=["raw/sources/missing.md"], items=[])
    monkeypatch.setattr(cli, "bundles", lambda _root: iter([("archive", SimpleNamespace(manifest=manifest))]))
    result = cli._archive_verify(root)
    assert result["ok"] is False
    assert result["missing_raw_dependencies"] == ["raw/sources/missing.md"]


def test_verify_uses_configured_entity_categories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from engine.index import IndexStore, SCOPES

    root = tmp_path / "vault"
    IndexStore(root).rebuild(*SCOPES)
    config = SimpleNamespace(vault=SimpleNamespace(
        root=root,
        settings=SimpleNamespace(layout=SimpleNamespace(entity_categories=("systems", "custom"))),
    ))
    monkeypatch.setattr(cli.EngineConfig, "load", lambda _vault: config)
    observed: dict[str, object] = {}

    def lint(_root: Path, **kwargs: object) -> dict[str, bool]:
        observed.update(kwargs)
        return {"ok": True}

    monkeypatch.setattr(cli, "lint_vault", lint)
    assert main(["verify", "--vault", "fixture"]) == 0
    assert observed["entity_categories"] == ("systems", "custom")
    capsys.readouterr()


@pytest.mark.skipif(os.name != "nt", reason="Windows extended path syntax")
def test_spec_export_rejects_windows_extended_path_inside_vault(tmp_path: Path) -> None:
    from engine.specs import export_specs

    root = tmp_path / "vault"
    source = root / "wiki/entities/shared-specs/team/specs/reference.md"
    source.parent.mkdir(parents=True)
    source.write_text("# Reference\n", encoding="utf-8")
    output = Path("\\\\?\\" + str((root / "export").resolve()))

    with pytest.raises(EngineError, match="invalid_output_path"):
        export_specs(root, output_root=output)
    assert not (root / "export").exists()


@pytest.mark.parametrize(
    ("operation", "relative"),
    [("lstat", "team"), ("mkdir", "team"), ("lstat", "team/specs/reference.md")],
)
def test_spec_export_maps_output_filesystem_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str, relative: str,
) -> None:
    from engine.specs import export_specs

    root = tmp_path / "vault"
    source = root / "wiki/entities/shared-specs/team/specs/reference.md"
    source.parent.mkdir(parents=True)
    source.write_text("# Reference\n", encoding="utf-8")
    output = tmp_path / "output"
    output.mkdir()
    denied = output / relative
    original = getattr(Path, operation)

    def fail_target(path: Path, *args: object, **kwargs: object):
        if path == denied:
            raise PermissionError("private detail")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, operation, fail_target)
    with pytest.raises(EngineError, match="invalid_output_path"):
        export_specs(root, output_root=output)
