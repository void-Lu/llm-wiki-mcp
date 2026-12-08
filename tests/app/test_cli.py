from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from app.cli import _parser, main


REPO = Path(__file__).resolve().parents[2]
GRAPH_FIXTURE = REPO / "tests" / "fixtures" / "retrieval" / "graph_v1"
V21_FIXTURE = REPO / "tests" / "fixtures" / "retrieval" / "v21_zero_vector"


def test_cli_exposes_v2_commands() -> None:
    assert _parser().parse_args(["eval", "--root", "C:/vault", "--dataset", "cases.jsonl"]).command == "eval"
    assert _parser().parse_args(["lint", "--contradictions", "--root", "C:/vault"]).command == "lint"
    with pytest.raises(SystemExit):
        _parser().parse_args(["bench", "--profile", "ci", "--output-dir", "reports"])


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
    ]) == 0

    assert json.loads(capfd.readouterr().out)["ok"] is True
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
