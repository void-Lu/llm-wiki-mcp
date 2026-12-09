from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from app.cli import _parser, main


REPO = Path(__file__).resolve().parents[2]
GRAPH_FIXTURE = REPO / "tests" / "fixtures" / "retrieval" / "graph_v1"
V21_FIXTURE = REPO / "tests" / "fixtures" / "retrieval" / "v21_zero_vector"
V22_FIXTURE = REPO / "tests" / "fixtures" / "retrieval" / "v22_cn_en_mixed"


def test_cli_exposes_v2_commands() -> None:
    assert _parser().parse_args(["eval", "--root", "C:/vault", "--dataset", "cases.jsonl"]).command == "eval"
    assert _parser().parse_args(["lint", "--contradictions", "--root", "C:/vault"]).command == "lint"
    assert _parser().parse_args(["lint", "--emit-repair-plan", "--out", "report.json", "--root", "C:/vault"]).emit_repair_plan
    assert _parser().parse_args(["server", "--profile", "core"]).profile == "core"
    assert _parser().parse_args(["server", "--profile", "full"]).profile == "full"
    with pytest.raises(SystemExit):
        _parser().parse_args(["bench", "--profile", "ci", "--output-dir", "reports"])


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
        "--measurement", "stdio-warm-steady-state",
    ]) == 0

    report = json.loads(capfd.readouterr().out)
    assert report["ok"] is True
    assert report["candidate"]["measurement"] == "stdio-warm-steady-state-v1"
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
    assert metrics["ranking"]["3"]["recall"] == 1
    assert metrics["false_positive_rate"] == 0
    assert metrics["superseded_false_recall_rate"] == 0
    assert metrics["contradicts_paired_rate"] == 1
    assert metrics["tier_order_ok"] == 1
    assert report["gate"]["status"] == "unproven"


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
    assert report["evaluated"] == 16
    assert report["zero_writes"] is True
    assert set(report["best"]["recall_at_1_3_5"]) == {"1", "3", "5"}
