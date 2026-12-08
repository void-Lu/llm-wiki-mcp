from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from app.cli import _parser, main


REPO = Path(__file__).resolve().parents[2]
GRAPH_FIXTURE = REPO / "tests" / "fixtures" / "retrieval" / "graph_v1"


def test_cli_exposes_only_the_v2_evaluation_command() -> None:
    assert _parser().parse_args(["eval", "--root", "C:/vault", "--dataset", "cases.jsonl"]).command == "eval"
    with pytest.raises(SystemExit):
        _parser().parse_args(["bench", "--profile", "ci", "--output-dir", "reports"])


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
